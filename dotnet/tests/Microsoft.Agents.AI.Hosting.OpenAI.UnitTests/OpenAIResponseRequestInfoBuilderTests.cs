// Copyright (c) Microsoft. All rights reserved.

using System.Text.Json;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses.Models;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Hosting.OpenAI.UnitTests;

/// <summary>
/// Tests for <see cref="OpenAIResponseRequestInfoBuilder"/>, in particular the mapping of the OpenAI
/// Responses <c>tool_choice</c> wire value onto its <see cref="ChatToolMode"/> equivalent.
/// </summary>
public sealed class OpenAIResponseRequestInfoBuilderTests
{
    [Fact]
    public void ToRequestInfo_MapsToolChoiceNone_ToChatToolModeNone()
    {
        // Arrange
        CreateResponse request = CreateRequestWithToolChoice("\"none\"");

        // Act
        OpenAIResponseRequestInfo info = request.ToRequestInfo();

        // Assert
        Assert.Equal(ChatToolMode.None, info.ToolChoice);
    }

    [Fact]
    public void ToRequestInfo_MapsToolChoiceAuto_ToChatToolModeAuto()
    {
        // Arrange
        CreateResponse request = CreateRequestWithToolChoice("\"auto\"");

        // Act
        OpenAIResponseRequestInfo info = request.ToRequestInfo();

        // Assert
        Assert.Equal(ChatToolMode.Auto, info.ToolChoice);
    }

    [Fact]
    public void ToRequestInfo_MapsToolChoiceRequired_ToRequireAny()
    {
        // Arrange
        CreateResponse request = CreateRequestWithToolChoice("\"required\"");

        // Act
        OpenAIResponseRequestInfo info = request.ToRequestInfo();

        // Assert
        Assert.Equal(ChatToolMode.RequireAny, info.ToolChoice);
    }

    [Fact]
    public void ToRequestInfo_MapsSpecificFunctionToolChoice_ToRequireSpecific()
    {
        // Arrange
        CreateResponse request = CreateRequestWithToolChoice("""{"type":"function","name":"get_weather"}""");

        // Act
        OpenAIResponseRequestInfo info = request.ToRequestInfo();

        // Assert
        RequiredChatToolMode required = Assert.IsType<RequiredChatToolMode>(info.ToolChoice);
        Assert.Equal("get_weather", required.RequiredFunctionName);
    }

    [Fact]
    public void ToRequestInfo_MapsUnrecognizedToolChoice_ToNull()
    {
        // Arrange
        CreateResponse request = CreateRequestWithToolChoice("\"something_else\"");

        // Act
        OpenAIResponseRequestInfo info = request.ToRequestInfo();

        // Assert
        Assert.Null(info.ToolChoice);
    }

    [Fact]
    public void ToRequestInfo_NoToolChoice_MapsToNull()
    {
        // Arrange
        CreateResponse request = new() { Input = "hello" };

        // Act
        OpenAIResponseRequestInfo info = request.ToRequestInfo();

        // Assert
        Assert.Null(info.ToolChoice);
    }

    /// <summary>An explicit choice without a function equivalent remains distinguishable from omission.</summary>
    [Theory]
    [InlineData("""{"type":"file_search"}""")]
    [InlineData("""{"name":"lookup"}""")]
    [InlineData("""{"type":2,"name":"lookup"}""")]
    [InlineData("""{"type":"function"}""")]
    [InlineData("""{"type":"function","name":42}""")]
    [InlineData("""{"type":"function","name":""}""")]
    [InlineData("[]")]
    public void ToRequestInfo_PreservesPresenceOfUnmappedChoice(string json)
    {
        // Arrange
        var request = CreateRequestWithToolChoice(json);

        // Act
        var info = request.ToRequestInfo();

        // Assert
        Assert.True(info.HasToolChoice);
        Assert.Null(info.ToolChoice);
    }

    /// <summary>Extracting client functions leaves other wire descriptors available to the host in order.</summary>
    [Fact]
    public void ConvertClientFunctionTools_PartitionsMixedDescriptors()
    {
        // Arrange
        JsonElement[] tools =
        [
            ParseElement("""{"type":"file_search","vector_store_ids":["vs_notes"]}"""),
            ParseElement("""{"type":"function","name":"read_title"}"""),
            ParseElement("""{"type":"function","name":""}"""),
            ParseElement("""{"type":"function","name":"read_page","parameters":[],"description":42,"strict":"true"}"""),
            ParseElement("""{"type":"extension"}""")
        ];

        // Act
        var (clientTools, remainingTools) = tools.ConvertClientFunctionTools();

        // Assert
        Assert.NotNull(clientTools);
        Assert.Collection(clientTools,
            tool => Assert.Equal("read_title", Assert.IsAssignableFrom<AIFunctionDeclaration>(tool).Name),
            tool =>
            {
                var function = Assert.IsAssignableFrom<AIFunctionDeclaration>(tool);
                Assert.Equal("read_page", function.Name);
                Assert.Equal(JsonValueKind.Object, function.JsonSchema.ValueKind);
                Assert.False(function.AdditionalProperties.ContainsKey("strict"));
            });
        Assert.NotNull(remainingTools);
        Assert.Collection(remainingTools,
            tool => Assert.True(JsonElement.DeepEquals(tools[0], tool)),
            tool => Assert.True(JsonElement.DeepEquals(tools[2], tool)),
            tool => Assert.True(JsonElement.DeepEquals(tools[4], tool)));
    }

    [Fact]
    public void ToRequestInfo_PreservesFunctionToolAsRawTool()
    {
        // Arrange
        CreateResponse request = new()
        {
            Input = "hello",
            Tools =
            [
                ParseElement(
                    """
                    {
                      "type": "function",
                      "name": "get_weather",
                      "description": "Retrieves current weather.",
                      "parameters": {
                        "type": "object",
                        "properties": {
                          "location": { "type": "string" }
                        },
                        "required": [ "location" ]
                      },
                      "strict": true
                    }
                    """)
            ]
        };

        // Act
        OpenAIResponseRequestInfo info = request.ToRequestInfo();

        // Assert
        JsonElement function = Assert.Single(info.Tools!);
        Assert.Equal("function", function.GetProperty("type").GetString());
        Assert.Equal("get_weather", function.GetProperty("name").GetString());
        Assert.Equal("Retrieves current weather.", function.GetProperty("description").GetString());
        Assert.True(function.GetProperty("parameters").GetProperty("properties").TryGetProperty("location", out _));
        Assert.True(function.GetProperty("strict").GetBoolean());
    }

    [Theory]
    [InlineData(null)]
    [InlineData(false)]
    [InlineData(true)]
    public void ConvertClientFunctionTools_PreservesMetadataAndStrict(bool? strict)
    {
        // Arrange
        string strictProperty = strict.HasValue ? $",\"strict\":{(strict.Value ? "true" : "false")}" : string.Empty;
        JsonElement[] tools =
        [
            ParseElement(
                $$$$"""
                {
                  "type":"function",
                  "name":"get_weather",
                  "description":"Retrieves current weather.",
                  "parameters":{"type":"object","properties":{"location":{"type":"string"}}}
                  {{{{strictProperty}}}}
                }
                """)
        ];

        // Act
        var (clientTools, remainingTools) = tools.ConvertClientFunctionTools();

        // Assert
        var function = Assert.IsAssignableFrom<AIFunctionDeclaration>(Assert.Single(clientTools!));
        Assert.Null(remainingTools);
        Assert.Equal("get_weather", function.Name);
        Assert.Equal("Retrieves current weather.", function.Description);
        Assert.Equal("string", function.JsonSchema.GetProperty("properties").GetProperty("location").GetProperty("type").GetString());
        Assert.Null(function.ReturnJsonSchema);
        if (strict.HasValue)
        {
            Assert.Equal(strict.Value, Assert.IsType<bool>(function.AdditionalProperties["strict"]));
        }
        else
        {
            Assert.False(function.AdditionalProperties.ContainsKey("strict"));
        }
    }

    private static CreateResponse CreateRequestWithToolChoice(string toolChoiceJson)
    {
        using JsonDocument document = JsonDocument.Parse(toolChoiceJson);
        return new()
        {
            Input = "hello",
            ToolChoice = document.RootElement.Clone(),
        };
    }

    private static JsonElement ParseElement(string json)
    {
        using JsonDocument document = JsonDocument.Parse(json);
        return document.RootElement.Clone();
    }
}
