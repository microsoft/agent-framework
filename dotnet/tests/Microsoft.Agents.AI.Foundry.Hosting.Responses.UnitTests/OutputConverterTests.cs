// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ClientModel.Primitives;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Azure.AI.AgentServer.Responses;
using Azure.AI.AgentServer.Responses.Models;
using Microsoft.Agents.AI.Workflows;
using Microsoft.Extensions.AI;
using Moq;
using OpenAI.Responses;
using MeaiTextContent = Microsoft.Extensions.AI.TextContent;
using OpenAIContext = OpenAI.OpenAIContext;

#pragma warning disable OPENAI001 // Experimental Responses API surfaces

namespace Microsoft.Agents.AI.Foundry.Hosting.Responses.UnitTests;

public class OutputConverterTests
{
    private static (ResponseEventStream stream, Mock<ResponseContext> mockContext) CreateTestStream()
    {
        var mockContext = new Mock<ResponseContext>("resp_" + new string('0', 46)) { CallBase = true };
        var request = new CreateResponseOptions { Model = "test-model" };
        var stream = new ResponseEventStream(mockContext.Object, request);
        return (stream, mockContext);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_EmptyStream_EmitsCompletedAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = ToAsync(Array.Empty<AgentResponseUpdate>());

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(updates, stream))
        {
            events.Add(evt);
        }

        Assert.Single(events);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[0]);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_SingleTextUpdate_EmitsMessageAndCompletedAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate
        {
            MessageId = "msg_1",
            Contents = [new MeaiTextContent("Hello, world!")]
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        // Expected: MessageAdded, TextAdded, TextDelta, TextDone, ContentDone, MessageDone, Completed
        Assert.True(events.Count >= 5, $"Expected at least 5 events, got {events.Count}");
        Assert.IsType<StreamingResponseOutputItemAddedUpdate>(events[0]);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_MultipleTextUpdates_EmitsStreamingDeltasAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("Hello, ")] },
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("world!")] },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Should have two text delta events among the others
        Assert.True(events.Count >= 6, $"Expected at least 6 events, got {events.Count}");
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_FunctionCallWithoutResult_EmitsFunctionCallWireItemAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate
        {
            Contents = [new FunctionCallContent("call_1", "get_weather",
                new Dictionary<string, object?> { ["city"] = "Seattle" })]
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        // A lone FunctionCallContent (no paired FunctionResultContent) is the
        // OpenAI Responses encoding of a HITL request: the caller is expected to
        // resume with a function_call_output for this call_id.
        Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>());
        Assert.Single(events.OfType<StreamingResponseFunctionCallArgumentsDoneUpdate>());
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ErrorContent_EmitsFailedAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate
        {
            Contents = [new ErrorContent("Something went wrong")]
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        Assert.IsType<StreamingResponseFailedUpdate>(events[^1]);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ErrorContent_DoesNotEmitCompletedAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate
        {
            Contents = [new ErrorContent("Failure")]
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        Assert.DoesNotContain(events, e => e is StreamingResponseCompletedUpdate);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_UsageContent_IncludesUsageInCompletedAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate
            {
                MessageId = "msg_1",
                Contents = [new MeaiTextContent("Hi")]
            },
            new AgentResponseUpdate
            {
                Contents = [new UsageContent(new UsageDetails
                {
                    InputTokenCount = 10,
                    OutputTokenCount = 5,
                    TotalTokenCount = 15
                })]
            }
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        var completedEvent = events.OfType<StreamingResponseCompletedUpdate>().SingleOrDefault();
        Assert.NotNull(completedEvent);
    }

    [Theory]
    [InlineData(34304L, 128L, null, null, 34304L, 128L)]
    [InlineData(34304L, 128L, 999L, 999L, 34304L, 128L)]
    [InlineData(0L, 0L, 999L, 999L, 0L, 0L)]
    [InlineData(null, null, null, null, 0L, 0L)]
    [InlineData(null, null, 34304L, 128L, 34304L, 128L)]
    [InlineData(34304L, null, 999L, 128L, 34304L, 128L)]
    [InlineData(null, 128L, 34304L, 999L, 34304L, 128L)]
    public async Task ConvertUpdatesToEventsAsync_UsageCounters_PreservesDetailsAsync(
        long? cachedTokens, long? reasoningTokens, long? legacyCachedTokens, long? legacyReasoningTokens,
        long expectedCachedTokens, long expectedReasoningTokens)
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var details = new UsageDetails
        {
            InputTokenCount = 34847,
            OutputTokenCount = 1000,
            TotalTokenCount = 35847,
            CachedInputTokenCount = cachedTokens,
            ReasoningTokenCount = reasoningTokens,
        };
        if (legacyCachedTokens is { } cached)
        {
            (details.AdditionalCounts ??= [])["InputTokenDetails.CachedTokenCount"] = cached;
        }

        if (legacyReasoningTokens is { } reasoning)
        {
            (details.AdditionalCounts ??= [])["OutputTokenDetails.ReasoningTokenCount"] = reasoning;
        }

        var updates = new[] { new AgentResponseUpdate { Contents = [new UsageContent(details)] } };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Assert
        var completed = Assert.Single(events.OfType<StreamingResponseCompletedUpdate>());
        var usage = Assert.IsType<ResponseTokenUsage>(completed.Response.Usage);
        Assert.Equal(34847, usage.InputTokenCount);
        Assert.Equal(1000, usage.OutputTokenCount);
        Assert.Equal(35847, usage.TotalTokenCount);
        Assert.Equal(expectedCachedTokens, usage.InputTokenDetails.CachedTokenCount);
        Assert.Equal(expectedReasoningTokens, usage.OutputTokenDetails.ReasoningTokenCount);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ConvertUpdatesToEventsAsync_UsageCounters_AccumulatesInTerminalEventAsync(bool fail)
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var updates = new List<AgentResponseUpdate>
        {
            new()
            {
                Contents = [new UsageContent(new UsageDetails
                {
                    InputTokenCount = 100, OutputTokenCount = 10, TotalTokenCount = 110,
                    CachedInputTokenCount = 64, ReasoningTokenCount = 2,
                })],
            },
            new()
            {
                Contents = [new UsageContent(new UsageDetails
                {
                    InputTokenCount = 200, OutputTokenCount = 20, TotalTokenCount = 220,
                    CachedInputTokenCount = 128, ReasoningTokenCount = 4,
                })],
            },
        };
        if (fail)
        {
            updates.Add(new AgentResponseUpdate { Contents = [new ErrorContent("Test failure")] });
        }

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Assert
        var terminal = Assert.Single(events);
        var usage = Assert.IsType<ResponseTokenUsage>(fail
            ? Assert.IsType<StreamingResponseFailedUpdate>(terminal).Response.Usage
            : Assert.IsType<StreamingResponseCompletedUpdate>(terminal).Response.Usage);
        Assert.Equal(300, usage.InputTokenCount);
        Assert.Equal(30, usage.OutputTokenCount);
        Assert.Equal(330, usage.TotalTokenCount);
        Assert.Equal(192, usage.InputTokenDetails.CachedTokenCount);
        Assert.Equal(6, usage.OutputTokenDetails.ReasoningTokenCount);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ReasoningContent_EmitsReasoningEventsAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate
        {
            Contents = [new TextReasoningContent("Let me think about this...")]
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        // Should have: ReasoningAdded, SummaryPartAdded, TextDelta, TextDone, SummaryDone, ReasoningDone, Completed
        Assert.True(events.Count >= 5, $"Expected at least 5 events for reasoning, got {events.Count}");
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_CancellationRequested_ThrowsAsync()
    {
        var (stream, _) = CreateTestStream();
        using var cts = new CancellationTokenSource();
        cts.Cancel();

        var updates = ToAsync(new[] { new AgentResponseUpdate { Contents = [new MeaiTextContent("test")] } });

        await Assert.ThrowsAnyAsync<OperationCanceledException>(async () =>
        {
            await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(updates, stream, cancellationToken: cts.Token))
            {
                // Should throw before yielding
            }
        });
    }

    // F-03
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_EmptyTextContent_NoTextDeltaEmittedAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("")] };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        Assert.DoesNotContain(events, e => e is StreamingResponseOutputTextDeltaUpdate);
        Assert.Contains(events, e => e is StreamingResponseCompletedUpdate);
    }

    // F-04
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_NullTextContent_NoTextDeltaEmittedAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent(null!)] };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        Assert.DoesNotContain(events, e => e is StreamingResponseOutputTextDeltaUpdate);
        Assert.Contains(events, e => e is StreamingResponseCompletedUpdate);
    }

    // F-07
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_DifferentMessageIds_CreatesMultipleMessagesAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("First")] },
            new AgentResponseUpdate { MessageId = "msg_2", Contents = [new MeaiTextContent("Second")] },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        Assert.Equal(2, events.OfType<StreamingResponseOutputItemAddedUpdate>().Count());
    }

    // F-08
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_NullMessageIds_TreatedAsSameMessageAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { MessageId = null, Contents = [new MeaiTextContent("First")] },
            new AgentResponseUpdate { MessageId = null, Contents = [new MeaiTextContent("Second")] },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>());
    }

    // G-02
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_FunctionCallClosesOpenMessageAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("thinking...")] },
            new AgentResponseUpdate { Contents = [new FunctionCallContent("call_1", "search", new Dictionary<string, object?> { ["q"] = "test" })] },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // FCC closes any in-flight assistant message, then emits its own function_call
        // wire item. Result: 2 output items (text message + function_call).
        Assert.Equal(2, events.OfType<StreamingResponseOutputItemAddedUpdate>().Count());
        Assert.Equal(2, events.OfType<StreamingResponseOutputItemDoneUpdate>().Count());
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    // G-03
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_FunctionCallWithNullArguments_EmitsEmptyJsonAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate
        {
            Contents = [new FunctionCallContent("call_1", "do_something", null)]
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_FunctionCallNonAsciiArguments_PreservesCharactersAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate
        {
            Contents = [new FunctionCallContent("call_1", "get_weather", new Dictionary<string, object?> { ["location"] = "Ереван" })]
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        // Assert
        var done = Assert.Single(events.OfType<StreamingResponseFunctionCallArgumentsDoneUpdate>());
        Assert.Equal("""{"location":"Ереван"}""", done.FunctionArguments.ToString());
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_FunctionCallHtmlSensitiveArguments_EscapesCharactersAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate
        {
            Contents = [new FunctionCallContent("call_1", "search", new Dictionary<string, object?> { ["query"] = "<tag>&" })]
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        // Assert
        var done = Assert.Single(events.OfType<StreamingResponseFunctionCallArgumentsDoneUpdate>());
        Assert.Equal("""{"query":"\u003Ctag\u003E\u0026"}""", done.FunctionArguments.ToString());
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ToolApprovalRequestNonAsciiArguments_PreservesCharactersAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var functionCall = new FunctionCallContent("call_1", "get_weather", new Dictionary<string, object?> { ["location"] = "Ереван" });
        var update = new AgentResponseUpdate { Contents = [new ToolApprovalRequestContent("af_request_1", functionCall)] };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream, new AgentSessionStateBag()))
        {
            events.Add(evt);
        }

        // Assert
        var added = Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>());
        var item = Assert.IsType<McpToolCallApprovalRequestItem>(added.Item);
        Assert.Equal("""{"location":"Ереван"}""", item.ToolArguments.ToString());
    }

    [Fact]
    public void EncodeFunctionResultAsJsonStringPayload_NonAsciiObject_PreservesCharacters()
    {
        // Arrange
        var result = new { city = "Ереван" };

        // Act
        string payload = OutputConverter.EncodeFunctionResultAsJsonStringPayload(result);

        // Assert
        Assert.Equal("""{"city":"Ереван"}""", System.Text.Json.JsonSerializer.Deserialize<string>(payload));
    }

    [Fact]
    public void EncodeFunctionResultAsJsonStringPayload_JsonElementWithEscapedUnicode_DecodesCharacters()
    {
        // Arrange
        using System.Text.Json.JsonDocument document = System.Text.Json.JsonDocument.Parse("""{"city":"\u0415"}""");

        // Act
        string payload = OutputConverter.EncodeFunctionResultAsJsonStringPayload(document.RootElement);

        // Assert
        Assert.Equal("""{"city":"Е"}""", System.Text.Json.JsonSerializer.Deserialize<string>(payload));
    }

    [Fact]
    public void EncodeFunctionResultAsJsonStringPayload_JsonDocumentWithEscapedUnicode_DecodesCharacters()
    {
        // Arrange
        using System.Text.Json.JsonDocument document = System.Text.Json.JsonDocument.Parse("""{"city":"\u0415"}""");

        // Act
        string payload = OutputConverter.EncodeFunctionResultAsJsonStringPayload(document);

        // Assert
        Assert.Equal("""{"city":"Е"}""", System.Text.Json.JsonSerializer.Deserialize<string>(payload));
    }

    /// <summary>A document-backed string tool result must not acquire an extra layer of JSON quoting.</summary>
    [Fact]
    public void EncodeFunctionResultAsJsonStringPayload_UnwrapsDocumentString()
    {
        // Arrange
        using System.Text.Json.JsonDocument document = System.Text.Json.JsonDocument.Parse("\"Stock: 3\\nReserved: 1\"");

        // Act
        string payload = OutputConverter.EncodeFunctionResultAsJsonStringPayload(document);

        // Assert
        Assert.Equal("Stock: 3\nReserved: 1", System.Text.Json.JsonSerializer.Deserialize<string>(payload));
    }

    // G-04
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_FunctionCallWithEmptyCallId_DoesNotEmitWireItemAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate
        {
            Contents = [new FunctionCallContent("", "do_something", new Dictionary<string, object?> { ["x"] = 1 })]
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        // Empty CallId is invalid for the wire format; emission is skipped.
        Assert.DoesNotContain(events, e => e is StreamingResponseOutputItemAddedUpdate);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    // G-05
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_MultipleFunctionCallsWithoutResults_EachEmitsWireItemAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { Contents = [new FunctionCallContent("call_1", "func_a", new Dictionary<string, object?> { ["a"] = 1 })] },
            new AgentResponseUpdate { Contents = [new FunctionCallContent("call_2", "func_b", new Dictionary<string, object?> { ["b"] = 2 })] },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Each lone FCC surfaces as its own function_call wire item (HITL request shape).
        Assert.Equal(2, events.OfType<StreamingResponseOutputItemAddedUpdate>().Count());
        Assert.Equal(2, events.OfType<StreamingResponseFunctionCallArgumentsDoneUpdate>().Count());
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    // H-02
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ReasoningWithNullText_EmitsEmptyStringAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate { Contents = [new TextReasoningContent(null)] };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        Assert.True(events.Count >= 5, $"Expected at least 5 events, got {events.Count}");
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    // H-03
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ReasoningClosesOpenMessageAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("partial")] },
            new AgentResponseUpdate { Contents = [new TextReasoningContent("thinking")] },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        Assert.Equal(2, events.OfType<StreamingResponseOutputItemAddedUpdate>().Count());
    }

    // I-02
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ErrorContentWithNullMessage_UsesDefaultMessageAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate { Contents = [new ErrorContent(null!)] };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        Assert.Contains(events, e => e is StreamingResponseFailedUpdate);
    }

    // I-03
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ErrorContentClosesOpenMessageAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("partial text")] },
            new AgentResponseUpdate { Contents = [new ErrorContent("Something broke")] },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        Assert.True(events.OfType<StreamingResponseOutputItemDoneUpdate>().Any());
        Assert.IsType<StreamingResponseFailedUpdate>(events[^1]);
    }

    // I-06
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ErrorAfterPartialText_ClosesMessageThenFailsAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("partial text")] },
            new AgentResponseUpdate { Contents = [new ErrorContent("Unexpected error")] },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        Assert.True(events.OfType<StreamingResponseOutputItemDoneUpdate>().Any());
        Assert.IsType<StreamingResponseFailedUpdate>(events[^1]);
        Assert.DoesNotContain(events, e => e is StreamingResponseCompletedUpdate);
    }

    // J-02
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_MultipleUsageUpdates_AccumulatesTokensAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("Hi")] },
            new AgentResponseUpdate { Contents = [new UsageContent(new UsageDetails { InputTokenCount = 10, OutputTokenCount = 5, TotalTokenCount = 15 })] },
            new AgentResponseUpdate { Contents = [new UsageContent(new UsageDetails { InputTokenCount = 20, OutputTokenCount = 10, TotalTokenCount = 30 })] },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        Assert.Contains(events, e => e is StreamingResponseCompletedUpdate);
    }

    // J-03
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_UsageWithZeroTokens_StillCompletesAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate
        {
            Contents = [new UsageContent(new UsageDetails { InputTokenCount = 0, OutputTokenCount = 0, TotalTokenCount = 0 })]
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        Assert.Contains(events, e => e is StreamingResponseCompletedUpdate);
    }

    // K-01
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_DataContent_IsSkippedWithNoEventsAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate { Contents = [new DataContent("data:image/png;base64,aWNv", "image/png")] };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        Assert.Single(events);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[0]);
    }

    // K-02
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_UriContent_IsSkippedWithNoEventsAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate { Contents = [new UriContent("https://example.com/file.txt", "text/plain")] };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        Assert.Single(events);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[0]);
    }

    // K-03
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_FunctionResultWithoutMatchingCall_EmitsFunctionCallOutputAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate { Contents = [new FunctionResultContent("call_1", "result data")] };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        // A FunctionResultContent always emits a function_call_output wire item; pairing
        // with a function_call (if any) is established by call_id at the wire layer.
        Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>());
        Assert.Single(events.OfType<StreamingResponseOutputItemDoneUpdate>());
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    // K-04
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_FunctionCallThenResult_EmitsPairedItemsAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { Contents = [new FunctionCallContent("call_1", "search", new Dictionary<string, object?> { ["q"] = "weather" })] },
            new AgentResponseUpdate { Contents = [new FunctionResultContent("call_1", "sunny")] },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Issue #5662: function_call and function_call_output must both surface as
        // wire items so Azure's stored conversation has a paired call+output and
        // resume via previous_response_id works.
        Assert.Equal(2, events.OfType<StreamingResponseOutputItemAddedUpdate>().Count());
        Assert.Equal(2, events.OfType<StreamingResponseOutputItemDoneUpdate>().Count());
        Assert.Single(events.OfType<StreamingResponseFunctionCallArgumentsDoneUpdate>());
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ToolboxCallThenResult_EmitsSingleMcpCallAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var stateBag = new AgentSessionStateBag();
        var localMcpFunctions = new Dictionary<string, LocalMcpExecutionContract>(StringComparer.Ordinal)
        {
            ["search"] = new("agent-tools", "search", RequiresApproval: false),
        };
        var updates = new[]
        {
            new AgentResponseUpdate
            {
                Contents = [new FunctionCallContent(
                    "call_toolbox",
                    "search",
                    new Dictionary<string, object?> { ["q"] = "weather" })]
            },
            new AgentResponseUpdate { Contents = [new FunctionResultContent("call_toolbox", "sunny")] },
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(
            ToAsync(updates),
            stream,
            stateBag,
            localMcpFunctions))
        {
            events.Add(evt);
        }

        // Assert
        Assert.Single(events.OfType<StreamingResponseMcpCallInProgressUpdate>());
        Assert.Single(events.OfType<StreamingResponseMcpCallArgumentsDeltaUpdate>());
        Assert.Single(events.OfType<StreamingResponseMcpCallArgumentsDoneUpdate>());
        Assert.Single(events.OfType<StreamingResponseMcpCallCompletedUpdate>());
        Assert.DoesNotContain(
            events.OfType<StreamingResponseOutputItemAddedUpdate>(),
            e => e.Item is FunctionCallResponseItem or FunctionCallOutputResponseItem);

        var added = Assert.IsType<McpToolCallItem>(
            Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>()).Item);
        var done = Assert.IsType<McpToolCallItem>(
            Assert.Single(events.OfType<StreamingResponseOutputItemDoneUpdate>()).Item);
        Assert.Equal(added.Id, done.Id);
        Assert.Equal("agent-tools", done.ServerLabel);
        Assert.Equal("search", done.ToolName);
        Assert.Equal("{\"q\":\"weather\"}", done.ToolArguments.ToString());
        Assert.Equal("sunny", done.ToolOutput);
        Assert.Equal(McpToolCallStatus.Completed, done.Status);

        var mapping = Assert.IsType<LocalMcpCallIdMap.CallEntry>(
            LocalMcpCallIdMap.ResolveEntry(stateBag, done.Id));
        Assert.Equal("call_toolbox", mapping.CallId);
        Assert.Equal("search", mapping.FunctionName);
        Assert.Equal("search", mapping.ToolName);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_FailedToolboxCall_EmitsMcpCallWithErrorPayloadAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var stateBag = new AgentSessionStateBag();
        var localMcpFunctions = new Dictionary<string, LocalMcpExecutionContract>(StringComparer.Ordinal)
        {
            ["search"] = new("agent-tools", "search", RequiresApproval: false),
        };
        var updates = new[]
        {
            new AgentResponseUpdate
            {
                Contents = [new FunctionCallContent("call_toolbox_fail", "search")]
            },
            new AgentResponseUpdate
            {
                Contents = [new FunctionResultContent("call_toolbox_fail", null) { Exception = new InvalidOperationException("tool exploded") }]
            },
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(
            ToAsync(updates),
            stream,
            stateBag,
            localMcpFunctions))
        {
            events.Add(evt);
        }

        // Assert
        var done = Assert.IsType<McpToolCallItem>(
            Assert.Single(events.OfType<StreamingResponseOutputItemDoneUpdate>()).Item);
        Assert.Equal(McpToolCallStatus.Failed, done.Status);
        Assert.NotNull(done.Error);
        using var errorDoc = System.Text.Json.JsonDocument.Parse(done.Error);
        Assert.Equal("tool exploded", errorDoc.RootElement.GetProperty("message").GetString());

        var replayed = InputConverter.ConvertOutputItemsToMessages([done], stateBag);
        var replayedResult = Assert.IsType<FunctionResultContent>(Assert.Single(replayed[1].Contents));
        Assert.NotNull(replayedResult.Exception);
        Assert.Contains("tool exploded", replayedResult.Exception!.Message, StringComparison.Ordinal);
    }

    /// <summary>A native MCP call and its result stay paired even without a session mapping.</summary>
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task ConvertUpdatesToEventsAsync_NativeMcpCallThenResult_EmitsSingleMcpCallAsync(bool hasSession)
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var stateBag = hasSession ? new AgentSessionStateBag() : null;
        var updates = new[]
        {
            new AgentResponseUpdate
            {
                Contents =
                [
                    new McpServerToolCallContent("mcp_call_1", "search", "remote-server")
                    {
                        Arguments = new Dictionary<string, object?> { ["q"] = "Ереван" },
                    }
                ]
            },
            new AgentResponseUpdate
            {
                Contents =
                [
                    new McpServerToolResultContent("mcp_call_1")
                    {
                        Outputs = [new MeaiTextContent("sunny")],
                    }
                ]
            },
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(
            ToAsync(updates),
            stream,
            stateBag))
        {
            events.Add(evt);
        }

        // Assert
        Assert.Single(events.OfType<StreamingResponseMcpCallInProgressUpdate>());
        Assert.Single(events.OfType<StreamingResponseMcpCallCompletedUpdate>());
        var done = Assert.IsType<McpToolCallItem>(
            Assert.Single(events.OfType<StreamingResponseOutputItemDoneUpdate>()).Item);
        Assert.Equal("remote-server", done.ServerLabel);
        Assert.Equal("search", done.ToolName);
        Assert.Equal("""{"q":"Ереван"}""", done.ToolArguments.ToString());
        Assert.Equal("sunny", done.ToolOutput);
        Assert.DoesNotContain(
            events.OfType<StreamingResponseOutputItemAddedUpdate>(),
            e => e.Item is FunctionCallResponseItem or FunctionCallOutputResponseItem);

        var replayMessages = InputConverter.ConvertOutputItemsToMessages([done], stateBag);
        string replayCallId = hasSession ? "mcp_call_1" : done.Id;
        Assert.Collection(
            replayMessages,
            message =>
            {
                Assert.Equal(ChatRole.Assistant, message.Role);
                var call = Assert.IsType<McpServerToolCallContent>(Assert.Single(message.Contents));
                Assert.Equal(replayCallId, call.CallId);
            },
            message =>
            {
                Assert.Equal(ChatRole.Tool, message.Role);
                var result = Assert.IsType<McpServerToolResultContent>(Assert.Single(message.Contents));
                Assert.Equal(replayCallId, result.CallId);
                Assert.Equal("sunny", Assert.IsType<MeaiTextContent>(Assert.Single(result.Outputs!)).Text);
            });
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ParallelToolboxCalls_CompleteIndependentlyAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var localMcpFunctions = new Dictionary<string, LocalMcpExecutionContract>(StringComparer.Ordinal)
        {
            ["search"] = new("agent-tools", "search", RequiresApproval: false),
            ["lookup"] = new("agent-tools", "lookup", RequiresApproval: false),
        };
        var updates = new[]
        {
            new AgentResponseUpdate
            {
                Contents =
                [
                    new FunctionCallContent(
                        "call_search",
                        "search",
                        new Dictionary<string, object?> { ["q"] = "weather" }),
                    new FunctionCallContent(
                        "call_lookup",
                        "lookup",
                        new Dictionary<string, object?> { ["id"] = 42 }),
                ]
            },
            new AgentResponseUpdate
            {
                Contents =
                [
                    new FunctionResultContent("call_lookup", "record 42"),
                    new FunctionResultContent("call_search", "sunny"),
                ]
            },
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(
            ToAsync(updates),
            stream,
            localMcpFunctions: localMcpFunctions))
        {
            events.Add(evt);
        }

        // Assert
        var doneItems = events
            .OfType<StreamingResponseOutputItemDoneUpdate>()
            .Select(e => Assert.IsType<McpToolCallItem>(e.Item))
            .ToArray();
        Assert.Equal(2, doneItems.Length);
        Assert.Equal(
            [("lookup", "record 42"), ("search", "sunny")],
            doneItems.Select(item => (item.ToolName, item.ToolOutput)).ToArray());
        Assert.DoesNotContain(
            events.OfType<StreamingResponseOutputItemAddedUpdate>(),
            e => e.Item is FunctionCallResponseItem or FunctionCallOutputResponseItem);
    }

    [Fact]
    public async Task LocalMcpInvocationMap_ConcurrentRecords_PreservesEveryEntryAsync()
    {
        const int ConcurrentCallCount = 32;
        const int Attempts = 10;

        for (int attempt = 0; attempt < Attempts; attempt++)
        {
            // Arrange
            var stateBag = new AgentSessionStateBag();
            using var ready = new CountdownEvent(ConcurrentCallCount);
            using var start = new ManualResetEventSlim();
            Task[] tasks = Enumerable.Range(0, ConcurrentCallCount)
                .Select(index => Task.Factory.StartNew(
                    () =>
                    {
                        ready.Signal();
                        start.Wait();
                        LocalMcpInvocationMap.Record(
                            stateBag,
                            $"call_{index}",
                            $"function_{index}",
                            $"tool_{index}",
                            "server",
                            "{}");
                    },
                    CancellationToken.None,
                    TaskCreationOptions.LongRunning,
                    TaskScheduler.Default))
                .ToArray();

            // Act
            bool allWorkersReady = ready.Wait(TimeSpan.FromSeconds(10));
            start.Set();
            Assert.True(allWorkersReady);
            await Task.WhenAll(tasks);

            // Assert
            for (int index = 0; index < ConcurrentCallCount; index++)
            {
                Assert.NotNull(LocalMcpInvocationMap.Consume(stateBag, $"call_{index}"));
            }
        }
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ApprovedToolboxResult_EmitsMcpCallAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var stateBag = new AgentSessionStateBag();
        string wireId = "mcpr_" + "1".PadLeft(50, '0');
        ToolApprovalIdMap.Record(
            stateBag,
            wireId,
            "ficc_call_toolbox",
            "call_toolbox",
            "search",
            "{\"q\":\"weather\"}",
            "agent-tools",
            "search");
        ToolApprovalIdMap.RecordDecision(stateBag, wireId, approved: true);

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(
            ToAsync([new AgentResponseUpdate
            {
                Contents = [new FunctionResultContent("call_toolbox", "sunny")]
            }]),
            stream,
            stateBag))
        {
            events.Add(evt);
        }

        // Assert
        var done = Assert.IsType<McpToolCallItem>(
            Assert.Single(events.OfType<StreamingResponseOutputItemDoneUpdate>()).Item);
        Assert.Equal("agent-tools", done.ServerLabel);
        Assert.Equal("search", done.ToolName);
        Assert.Equal("sunny", done.ToolOutput);
        Assert.DoesNotContain(
            events.OfType<StreamingResponseOutputItemAddedUpdate>(),
            e => e.Item is FunctionCallOutputResponseItem);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ApprovedToolboxResult_ReplayedResultThrowsAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var stateBag = new AgentSessionStateBag();
        string wireId = "mcpr_" + "3".PadLeft(50, '0');
        ToolApprovalIdMap.Record(
            stateBag,
            wireId,
            "ficc_call_toolbox",
            "call_toolbox",
            "search",
            "{\"q\":\"weather\"}",
            "agent-tools",
            "search");
        ToolApprovalIdMap.RecordDecision(stateBag, wireId, approved: true);

        // Act
        async Task ConvertAsync()
        {
            await foreach (var _ in OutputConverter.ConvertUpdatesToEventsAsync(
                ToAsync(
                [
                    new AgentResponseUpdate
                    {
                        Contents = [new FunctionResultContent("call_toolbox", "sunny")]
                    },
                    new AgentResponseUpdate
                    {
                        Contents = [new FunctionResultContent("call_toolbox", "sunny again")]
                    },
                ]),
                stream,
                stateBag))
            {
                // Intentionally empty: enumerate all updates to trigger duplicate-result validation.
            }
        }

        var exception = await Assert.ThrowsAsync<InvalidOperationException>(ConvertAsync);

        // Assert
        Assert.Contains("already been consumed", exception.Message, StringComparison.Ordinal);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_RejectedToolboxResult_DoesNotEmitMcpCallAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var stateBag = new AgentSessionStateBag();
        string wireId = "mcpr_" + "2".PadLeft(50, '0');
        ToolApprovalIdMap.Record(
            stateBag,
            wireId,
            "ficc_call_toolbox",
            "call_toolbox",
            "search",
            "{\"q\":\"weather\"}",
            "agent-tools",
            "search");
        ToolApprovalIdMap.RecordDecision(stateBag, wireId, approved: false);

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(
            ToAsync([new AgentResponseUpdate
            {
                Contents = [new FunctionResultContent("call_toolbox", "Tool call rejected by user.")]
            }]),
            stream,
            stateBag))
        {
            events.Add(evt);
        }

        // Assert
        Assert.DoesNotContain(events, e => e is StreamingResponseOutputItemAddedUpdate or StreamingResponseOutputItemDoneUpdate);
        Assert.IsType<StreamingResponseCompletedUpdate>(Assert.Single(events));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ConvertUpdatesToEventsAsync_ReusedCallId_UsesLatestDecidedApprovalAsync(bool legacyState)
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var stateBag = new AgentSessionStateBag();
        string oldWireId = "mcpr_" + "4".PadLeft(50, '0');
        ToolApprovalIdMap.Record(
            stateBag,
            oldWireId,
            "ficc_old",
            "call_reused",
            "old_search",
            "{}",
            "old-server",
            "old_search");
        ToolApprovalIdMap.RecordDecision(stateBag, oldWireId, approved: false);

        string currentWireId = "mcpr_" + "5".PadLeft(50, '0');
        ToolApprovalIdMap.Record(
            stateBag,
            currentWireId,
            "ficc_current",
            "call_reused",
            "current_search",
            """{"q":"weather"}""",
            "current-server",
            "current_search");
        ToolApprovalIdMap.RecordDecision(stateBag, currentWireId, approved: true);

        string pendingWireId = ToolApprovalIdMap.ComputeWireId("ficc_pending");
        ToolApprovalIdMap.Record(
            stateBag,
            pendingWireId,
            "ficc_pending",
            "call_reused",
            "pending_search",
            "{}",
            "pending-server",
            "pending_search");

        if (legacyState)
        {
            // Older sessions persisted the approval entries but not the decision index.
            var legacyStateBag = new AgentSessionStateBag();
            legacyStateBag.SetValue(
                ToolApprovalIdMap.StateBagKey,
                stateBag.GetValue<Dictionary<string, ToolApprovalIdMap.ApprovalEntry>>(ToolApprovalIdMap.StateBagKey));
            stateBag = AgentSessionStateBag.Deserialize(legacyStateBag.Serialize());
        }

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(
            ToAsync([new AgentResponseUpdate
            {
                Contents = [new FunctionResultContent("call_reused", "sunny")]
            }]),
            stream,
            stateBag))
        {
            events.Add(evt);
        }

        // Assert
        var done = Assert.IsType<McpToolCallItem>(
            Assert.Single(events.OfType<StreamingResponseOutputItemDoneUpdate>()).Item);
        Assert.Equal("current-server", done.ServerLabel);
        Assert.Equal("current_search", done.ToolName);
        Assert.Equal("sunny", done.ToolOutput);
    }

    // K-05: An FCC with an empty CallId is dropped without disturbing in-flight text.
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_FunctionCallEmptyCallIdMidText_PreservesTextBoundaryAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("Hello, ")] },
            new AgentResponseUpdate { Contents = [new FunctionCallContent(string.Empty, "skipped", new Dictionary<string, object?>())] },
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("world!")] },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // The FCC is skipped (no CallId), and because we now validate CallId before
        // closing the in-flight assistant message, both text deltas land in the same
        // output item — only one message-added event is emitted.
        Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>());
        Assert.Equal(2, events.OfType<StreamingResponseOutputTextDeltaUpdate>().Count());
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    // K-06: FRC payloads are wrapped as JSON string literals on the wire so the field is
    // always a spec-compliant OpenAI Responses `function_call_output.output` string value.
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_FunctionResultStringPayload_EmittedAsJsonStringAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate { Contents = [new FunctionResultContent("call_1", "sunny")] };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        var added = Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>());
        var output = Assert.IsType<FunctionCallOutputResponseItem>(added.Item);
        Assert.Equal("sunny", output.FunctionOutput);
        string wireJson = ModelReaderWriter.Write(output, ModelReaderWriterOptions.Json, OpenAIContext.Default).ToString();
        Assert.Contains("\"output\":\"sunny\"", wireJson);
    }

    // K-06b: List/object FRC payloads must be JSON-stringified into a JSON string value
    // so the OpenAI .NET client (FunctionCallOutputResponseItem.FunctionOutput: string) can parse them.
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_FunctionResultObjectPayload_EmittedAsJsonStringAsync()
    {
        var (stream, _) = CreateTestStream();
        var todoList = new[] { new { id = 1, text = "Buy milk" } };
        var update = new AgentResponseUpdate { Contents = [new FunctionResultContent("call_1", todoList)] };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        var added = Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>());
        var output = Assert.IsType<FunctionCallOutputResponseItem>(added.Item);
        Assert.Equal("[{\"id\":1,\"text\":\"Buy milk\"}]", output.FunctionOutput);
    }

    // K-06c: A JsonElement of kind String must not be double-encoded.
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_FunctionResultJsonElementStringPayload_NotDoubleEncodedAsync()
    {
        var (stream, _) = CreateTestStream();
        using var doc = System.Text.Json.JsonDocument.Parse("\"sunny\"");
        var update = new AgentResponseUpdate { Contents = [new FunctionResultContent("call_1", doc.RootElement.Clone())] };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        var added = Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>());
        var output = Assert.IsType<FunctionCallOutputResponseItem>(added.Item);
        Assert.Equal("sunny", output.FunctionOutput);
    }

    // K-06d: A JsonElement of non-string kind (e.g. array) must be JSON-stringified, not
    // emitted as a raw JSON array on the wire.
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_FunctionResultJsonElementArrayPayload_EmittedAsJsonStringAsync()
    {
        var (stream, _) = CreateTestStream();
        using var doc = System.Text.Json.JsonDocument.Parse("[{\"id\":1}]");
        var update = new AgentResponseUpdate { Contents = [new FunctionResultContent("call_1", doc.RootElement.Clone())] };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        var added = Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>());
        var output = Assert.IsType<FunctionCallOutputResponseItem>(added.Item);
        Assert.Equal("[{\"id\":1}]", output.FunctionOutput);
    }

    /// <summary>An absent function result does not become the literal JSON value null on the wire.</summary>
    [Theory]
    [InlineData(false, "")]
    [InlineData(true, "null")]
    public async Task ConvertUpdatesToEventsAsync_NullFunctionResult_PreservesWirePayloadAsync(bool explicitJsonNull, string expected)
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        using var jsonNull = System.Text.Json.JsonDocument.Parse("null");
        var update = new AgentResponseUpdate
        {
            Contents = [new FunctionResultContent("call_inventory", explicitJsonNull ? jsonNull.RootElement : null)],
        };

        // Act
        var events = await CollectAsync(stream, update);

        // Assert
        var output = Assert.IsType<FunctionCallOutputResponseItem>(Assert.Single(events.OfType<StreamingResponseOutputItemDoneUpdate>()).Item);
        Assert.Equal(expected, output.FunctionOutput);
        var message = Assert.Single(InputConverter.ConvertOutputItemsToMessages([output]));
        var replayedResult = Assert.IsType<FunctionResultContent>(Assert.Single(message.Contents));
        Assert.Equal("call_inventory", replayedResult.CallId);
        Assert.Equal(expected, Assert.IsType<string>(replayedResult.Result));
    }

    // K-06e: Regression — the FunctionCallOutputResponseItem must have a populated Id
    // and a matching wire id on the added/done events. The Foundry storage layer extracts
    // a partition id from this field and throws "ID cannot be null or empty (Parameter 'id')"
    // when it is missing.
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_FunctionResult_OutputItemHasIdAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate { Contents = [new FunctionResultContent("call_1", "sunny")] };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        var added = Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>());
        var done = Assert.Single(events.OfType<StreamingResponseOutputItemDoneUpdate>());

        var addedOutput = Assert.IsType<FunctionCallOutputResponseItem>(added.Item);
        var doneOutput = Assert.IsType<FunctionCallOutputResponseItem>(done.Item);

        Assert.False(string.IsNullOrEmpty(addedOutput.Id));
        Assert.False(string.IsNullOrEmpty(doneOutput.Id));
        Assert.Equal(addedOutput.Id, doneOutput.Id);
        Assert.Equal("call_1", addedOutput.CallId);
        Assert.Equal("call_1", doneOutput.CallId);
    }

    // L-01
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ExecutorInvokedEvent_EmitsWorkflowActionItemAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate { RawRepresentation = new ExecutorInvokedEvent("executor_1", "invoked") };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        Assert.Contains(events, e => e is StreamingResponseOutputItemAddedUpdate);
        Assert.Contains(events, e => e is StreamingResponseOutputItemDoneUpdate);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    // L-02
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ExecutorCompletedEvent_EmitsCompletedWorkflowActionAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate { RawRepresentation = new ExecutorCompletedEvent("executor_1", null) };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        Assert.Contains(events, e => e is StreamingResponseOutputItemAddedUpdate);
        Assert.Contains(events, e => e is StreamingResponseOutputItemDoneUpdate);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    // L-03
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ExecutorFailedEvent_EmitsFailedWorkflowActionAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate { RawRepresentation = new ExecutorFailedEvent("executor_1", new InvalidOperationException("test error")) };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        Assert.Contains(events, e => e is StreamingResponseOutputItemAddedUpdate);
        Assert.Contains(events, e => e is StreamingResponseOutputItemDoneUpdate);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    // L-04
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_WorkflowEventClosesOpenMessageAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("partial")] },
            new AgentResponseUpdate { RawRepresentation = new ExecutorInvokedEvent("exec_1", "invoked") },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        Assert.Equal(2, events.OfType<StreamingResponseOutputItemAddedUpdate>().Count());
    }

    // L-06
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_InterleavedWorkflowAndTextEventsAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { RawRepresentation = new ExecutorInvokedEvent("exec_1", "invoked") },
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("Agent says hello")] },
            new AgentResponseUpdate { RawRepresentation = new ExecutorCompletedEvent("exec_1", null) },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        Assert.Equal(3, events.OfType<StreamingResponseOutputItemAddedUpdate>().Count());
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    // M-01
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_TextThenFunctionCallThenText_ProducesCorrectSequenceAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("Let me check...")] },
            new AgentResponseUpdate { Contents = [new FunctionCallContent("call_1", "search", new Dictionary<string, object?> { ["q"] = "weather" })] },
            new AgentResponseUpdate { MessageId = "msg_2", Contents = [new MeaiTextContent("Here are the results")] },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // text(msg_1) → function_call(call_1) → text(msg_2): three output items.
        Assert.Equal(3, events.OfType<StreamingResponseOutputItemAddedUpdate>().Count());
    }

    // M-02
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ReasoningThenText_ProducesCorrectSequenceAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { Contents = [new TextReasoningContent("Thinking about the answer...")] },
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("The answer is 42")] },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        Assert.Equal(2, events.OfType<StreamingResponseOutputItemAddedUpdate>().Count());
    }

    // M-03
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_TextThenError_EmitsMessageThenFailedAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("Starting...")] },
            new AgentResponseUpdate { Contents = [new ErrorContent("Unexpected error")] },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        Assert.IsType<StreamingResponseFailedUpdate>(events[^1]);
        Assert.DoesNotContain(events, e => e is StreamingResponseCompletedUpdate);
        Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>());
    }

    // M-04
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_FunctionCallThenTextThenFunctionCall_ProducesThreeItemsAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { Contents = [new FunctionCallContent("call_1", "func_a", new Dictionary<string, object?> { ["a"] = 1 })] },
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("Processing...")] },
            new AgentResponseUpdate { Contents = [new FunctionCallContent("call_2", "func_b", new Dictionary<string, object?> { ["b"] = 2 })] },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Three output items: function_call(call_1), text(msg_1), function_call(call_2).
        Assert.Equal(3, events.OfType<StreamingResponseOutputItemAddedUpdate>().Count());
    }

    // ===== Workflow content flow tests (W series) =====
    // These simulate the exact update patterns that WorkflowSession.InvokeStageAsync() produces
    // when wrapping a Workflow as an AIAgent via AsAIAgent().

    // W-01: Multi-executor text output — different MessageIds cause separate messages
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_MultiExecutorTextOutput_CreatesSeparateMessagesAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            // Executor 1 invoked (RawRepresentation)
            new AgentResponseUpdate { RawRepresentation = new ExecutorInvokedEvent("agent_1", "start") },
            // Executor 1 produces text (unwrapped AgentResponseUpdateEvent)
            new AgentResponseUpdate { MessageId = "msg_agent1", Contents = [new MeaiTextContent("Hello from agent 1")] },
            // Executor 1 completed
            new AgentResponseUpdate { RawRepresentation = new ExecutorCompletedEvent("agent_1", null) },
            // Executor 2 invoked
            new AgentResponseUpdate { RawRepresentation = new ExecutorInvokedEvent("agent_2", "start") },
            // Executor 2 produces text (different MessageId)
            new AgentResponseUpdate { MessageId = "msg_agent2", Contents = [new MeaiTextContent("Hello from agent 2")] },
            // Executor 2 completed
            new AgentResponseUpdate { RawRepresentation = new ExecutorCompletedEvent("agent_2", null) },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // 2 workflow action items (invoked) + 1 text message + 2 workflow action items (completed) + 1 text message = 6 output items
        Assert.Equal(6, events.OfType<StreamingResponseOutputItemAddedUpdate>().Count());
        // 2 text deltas (one per agent)
        Assert.Equal(2, events.OfType<StreamingResponseOutputTextDeltaUpdate>().Count());
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    // W-02: Workflow error via ErrorContent (as produced by WorkflowSession for WorkflowErrorEvent)
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_WorkflowErrorAsContent_EmitsFailedAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { RawRepresentation = new ExecutorInvokedEvent("agent_1", "start") },
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("Starting work...")] },
            // WorkflowErrorEvent is converted to ErrorContent by WorkflowSession
            new AgentResponseUpdate { Contents = [new ErrorContent("Workflow execution failed")] },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Should close the open message, then emit failed
        Assert.True(events.OfType<StreamingResponseOutputItemDoneUpdate>().Any());
        Assert.IsType<StreamingResponseFailedUpdate>(events[^1]);
        Assert.DoesNotContain(events, e => e is StreamingResponseCompletedUpdate);
    }

    // W-03: Function call from workflow executor (e.g. handoff agent calling transfer_to_agent)
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_WorkflowFunctionCall_EmitsFunctionCallEventsAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { RawRepresentation = new ExecutorInvokedEvent("triage_agent", "start") },
            // Agent produces function call (handoff)
            new AgentResponseUpdate
            {
                Contents = [new FunctionCallContent("call_handoff", "transfer_to_code_expert",
                    new Dictionary<string, object?> { ["reason"] = "User asked about code" })]
            },
            new AgentResponseUpdate { RawRepresentation = new ExecutorCompletedEvent("triage_agent", null) },
            new AgentResponseUpdate { RawRepresentation = new ExecutorInvokedEvent("code_expert", "start") },
            new AgentResponseUpdate { MessageId = "msg_expert", Contents = [new MeaiTextContent("Here's how async/await works...")] },
            new AgentResponseUpdate { RawRepresentation = new ExecutorCompletedEvent("code_expert", null) },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Workflow actions: 4. Lone FCC: 1 (function_call wire item).
        // Text message: 1. Total output items: 6.
        Assert.Equal(6, events.OfType<StreamingResponseOutputItemAddedUpdate>().Count());
        Assert.Single(events.OfType<StreamingResponseFunctionCallArgumentsDoneUpdate>());
        Assert.Contains(events, e => e is StreamingResponseOutputTextDeltaUpdate);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    // W-04: Informational events (superstep, workflow started) are silently skipped
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_InformationalWorkflowEvents_AreSkippedAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { RawRepresentation = new WorkflowStartedEvent("start") },
            new AgentResponseUpdate { RawRepresentation = new SuperStepStartedEvent(1) },
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("Result")] },
            new AgentResponseUpdate { RawRepresentation = new SuperStepCompletedEvent(1) },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Only one output item (the text message), no workflow action items for informational events
        Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>());
        Assert.Contains(events, e => e is StreamingResponseOutputTextDeltaUpdate);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    // W-05: Warning events are silently skipped
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_WorkflowWarningEvent_IsSkippedAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { RawRepresentation = new WorkflowWarningEvent("Agent took too long") },
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("Done")] },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>());
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    // W-06: Streaming text from multiple workflow turns (same executor, different message IDs)
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_MultiTurnSameExecutor_CreatesSeparateMessagesAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { RawRepresentation = new ExecutorInvokedEvent("agent_1", "start") },
            new AgentResponseUpdate { MessageId = "msg_turn1", Contents = [new MeaiTextContent("First response")] },
            new AgentResponseUpdate { RawRepresentation = new ExecutorCompletedEvent("agent_1", null) },
            // Same executor invoked again (second superstep)
            new AgentResponseUpdate { RawRepresentation = new ExecutorInvokedEvent("agent_1", "start") },
            new AgentResponseUpdate { MessageId = "msg_turn2", Contents = [new MeaiTextContent("Second response")] },
            new AgentResponseUpdate { RawRepresentation = new ExecutorCompletedEvent("agent_1", null) },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // 4 workflow action items + 2 text messages = 6 output items
        Assert.Equal(6, events.OfType<StreamingResponseOutputItemAddedUpdate>().Count());
        Assert.Equal(2, events.OfType<StreamingResponseOutputTextDeltaUpdate>().Count());
    }

    // W-07: Executor failure mid-stream with partial text
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ExecutorFailureAfterPartialText_ClosesMessageAndEmitsFailureAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { RawRepresentation = new ExecutorInvokedEvent("agent_1", "start") },
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("Starting to process...")] },
            new AgentResponseUpdate { RawRepresentation = new ExecutorFailedEvent("agent_1", new InvalidOperationException("Agent crashed")) },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Text message should be closed before the failed workflow action item
        Assert.True(events.OfType<StreamingResponseOutputItemDoneUpdate>().Any());
        // Workflow action items: invoked + failed = 2, plus text message = 3
        Assert.Equal(3, events.OfType<StreamingResponseOutputItemAddedUpdate>().Count());
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    // W-08: Full handoff pattern — triage → function call → target agent text
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_FullHandoffPattern_ProducesCorrectEventSequenceAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            // Workflow lifecycle
            new AgentResponseUpdate { RawRepresentation = new SuperStepStartedEvent(1) },
            new AgentResponseUpdate { RawRepresentation = new ExecutorInvokedEvent("triage", "start") },
            // Triage agent decides to hand off
            new AgentResponseUpdate
            {
                Contents = [new FunctionCallContent("call_1", "transfer_to_expert",
                    new Dictionary<string, object?> { ["reason"] = "technical question" })]
            },
            new AgentResponseUpdate { RawRepresentation = new ExecutorCompletedEvent("triage", null) },
            new AgentResponseUpdate { RawRepresentation = new SuperStepCompletedEvent(1) },
            // Next superstep
            new AgentResponseUpdate { RawRepresentation = new SuperStepStartedEvent(2) },
            new AgentResponseUpdate { RawRepresentation = new ExecutorInvokedEvent("expert", "start") },
            // Expert agent responds with text
            new AgentResponseUpdate { MessageId = "msg_expert_1", Contents = [new MeaiTextContent("Let me explain...")] },
            new AgentResponseUpdate { MessageId = "msg_expert_1", Contents = [new MeaiTextContent(" Here's how it works.")] },
            new AgentResponseUpdate { RawRepresentation = new ExecutorCompletedEvent("expert", null) },
            new AgentResponseUpdate { RawRepresentation = new SuperStepCompletedEvent(2) },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Workflow actions: 4. Lone FCC: 1 (function_call wire item).
        // Text message: 1. Total output items: 6.
        Assert.Equal(6, events.OfType<StreamingResponseOutputItemAddedUpdate>().Count());
        Assert.Single(events.OfType<StreamingResponseFunctionCallArgumentsDoneUpdate>());
        // Two text deltas for the two streaming chunks
        Assert.Equal(2, events.OfType<StreamingResponseOutputTextDeltaUpdate>().Count());
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    // W-09: SubworkflowErrorEvent treated as informational (error content comes separately)
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_SubworkflowErrorEvent_IsSkippedAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { RawRepresentation = new SubworkflowErrorEvent("sub_1", new InvalidOperationException("sub failed")) },
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("Recovered")] },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // SubworkflowErrorEvent extends WorkflowErrorEvent which falls through to default skip
        Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>());
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    // W-10: Mixed content types from workflow — reasoning + text
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_WorkflowReasoningThenText_ProducesCorrectSequenceAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { RawRepresentation = new ExecutorInvokedEvent("thinking_agent", "start") },
            // Agent produces reasoning content
            new AgentResponseUpdate { Contents = [new TextReasoningContent("Analyzing the problem...")] },
            // Then text response
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("The answer is 42")] },
            new AgentResponseUpdate { RawRepresentation = new ExecutorCompletedEvent("thinking_agent", null) },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Workflow actions: 2 (invoked + completed), reasoning: 1, text message: 1 = 4 output items
        Assert.Equal(4, events.OfType<StreamingResponseOutputItemAddedUpdate>().Count());
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    // W-11: Usage content accumulated across workflow executors
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_WorkflowUsageAcrossExecutors_AccumulatesCorrectlyAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { RawRepresentation = new ExecutorInvokedEvent("agent_1", "start") },
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("Response 1")] },
            new AgentResponseUpdate { Contents = [new UsageContent(new UsageDetails { InputTokenCount = 100, OutputTokenCount = 50, TotalTokenCount = 150 })] },
            new AgentResponseUpdate { RawRepresentation = new ExecutorCompletedEvent("agent_1", null) },
            new AgentResponseUpdate { RawRepresentation = new ExecutorInvokedEvent("agent_2", "start") },
            new AgentResponseUpdate { MessageId = "msg_2", Contents = [new MeaiTextContent("Response 2")] },
            new AgentResponseUpdate { Contents = [new UsageContent(new UsageDetails { InputTokenCount = 200, OutputTokenCount = 100, TotalTokenCount = 300 })] },
            new AgentResponseUpdate { RawRepresentation = new ExecutorCompletedEvent("agent_2", null) },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Usage should be accumulated in the completed event
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    // W-12: Empty workflow — only lifecycle events, no content
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_EmptyWorkflowOnlyLifecycle_EmitsOnlyCompletedAsync()
    {
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { RawRepresentation = new WorkflowStartedEvent("start") },
            new AgentResponseUpdate { RawRepresentation = new SuperStepStartedEvent(1) },
            new AgentResponseUpdate { RawRepresentation = new SuperStepCompletedEvent(1) },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Only the terminal completed event
        Assert.Single(events);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[0]);
    }

    // === Tool-approval (HITL) wire-format coverage ===

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ToolApprovalRequest_EmitsMcpApprovalRequestAsync()
    {
        var (stream, _) = CreateTestStream();
        var stateBag = new AgentSessionStateBag();
        const string AfRequestId = "af_request_abc";
        var functionCall = new FunctionCallContent("call_1", "delete_resource",
            new Dictionary<string, object?> { ["target"] = "db" });
        var approval = new ToolApprovalRequestContent(AfRequestId, functionCall);

        var update = new AgentResponseUpdate { Contents = [approval] };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream, stateBag))
        {
            events.Add(evt);
        }

        var added = Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>());
        var item = Assert.IsType<McpToolCallApprovalRequestItem>(added.Item);
        Assert.Equal("agent_framework", item.ServerLabel);
        Assert.Equal("delete_resource", item.ToolName);
        Assert.Contains("\"target\":\"db\"", item.ToolArguments.ToString());
        Assert.StartsWith("mcpr_", item.Id);

        // Mapping persisted to state bag.
        Assert.Equal(AfRequestId, ToolApprovalIdMap.Resolve(stateBag, item.Id));
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ToolboxApprovalRequest_UsesToolboxMcpIdentityAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var stateBag = new AgentSessionStateBag();
        var localMcpFunctions = new Dictionary<string, LocalMcpExecutionContract>(StringComparer.Ordinal)
        {
            ["delete_resource"] = new("agent-tools", "delete_resource", RequiresApproval: true),
        };
        var functionCall = new FunctionCallContent(
            "call_1",
            "delete_resource",
            new Dictionary<string, object?> { ["target"] = "db" });
        var update = new AgentResponseUpdate
        {
            Contents =
            [
                functionCall,
                new ToolApprovalRequestContent("af_request_abc", functionCall),
            ]
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(
            ToAsync([update]),
            stream,
            stateBag,
            localMcpFunctions))
        {
            events.Add(evt);
        }

        // Assert
        var item = Assert.IsType<McpToolCallApprovalRequestItem>(
            Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>()).Item);
        Assert.Equal("agent-tools", item.ServerLabel);
        Assert.Equal("delete_resource", item.ToolName);
        Assert.DoesNotContain(
            events.OfType<StreamingResponseOutputItemAddedUpdate>(),
            e => e.Item is McpToolCallItem or FunctionCallResponseItem);

        var mapping = Assert.IsType<ToolApprovalIdMap.ApprovalEntry>(
            ToolApprovalIdMap.ResolveEntry(stateBag, item.Id));
        Assert.Equal("agent-tools", mapping.McpServerLabel);
        Assert.Equal("delete_resource", mapping.McpToolName);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ConvertUpdatesToEventsAsync_NativeMcpApprovalRequest_RoundTripsMcpToolCallAsync(bool hasOutputs)
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var stateBag = new AgentSessionStateBag();
        var toolCall = new McpServerToolCallContent("mcp_call_approval", "delete_resource", "remote-server")
        {
            Arguments = new Dictionary<string, object?> { ["target"] = "Ереван" },
        };
        var update = new AgentResponseUpdate
        {
            Contents = [new ToolApprovalRequestContent("mcp_request_approval", toolCall)]
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(
            ToAsync([update]),
            stream,
            stateBag))
        {
            events.Add(evt);
        }

        // Assert
        var item = Assert.IsType<McpToolCallApprovalRequestItem>(
            Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>()).Item);
        Assert.Equal("remote-server", item.ServerLabel);
        Assert.Equal("delete_resource", item.ToolName);
        Assert.Equal("""{"target":"Ереван"}""", item.ToolArguments.ToString());

        var messages = InputConverter.ConvertItemsToMessages(
            [new McpToolCallApprovalResponseItem(item.Id, approved: true)],
            stateBag);
        var response = Assert.IsType<ToolApprovalResponseContent>(Assert.Single(messages[0].Contents));
        var replayedCall = Assert.IsType<McpServerToolCallContent>(response.ToolCall);
        Assert.Equal("mcp_call_approval", replayedCall.CallId);
        Assert.Equal("remote-server", replayedCall.ServerName);
        Assert.Equal("delete_resource", replayedCall.Name);

        const string ImageData = "data:image/png;base64,iVBORw0KGgo=";
        var reportUri = new Uri("https://example.com/report");
        var result = new McpServerToolResultContent(replayedCall.CallId)
        {
            Outputs = hasOutputs ? [new MeaiTextContent("Done"), new DataContent(ImageData, "image/png"), new UriContent(reportUri, "text/plain")] : [],
        };
        var (resultStream, _) = CreateTestStream();
        var resultEvents = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(
            ToAsync([new AgentResponseUpdate { Contents = [result] }]),
            resultStream,
            stateBag))
        {
            resultEvents.Add(evt);
        }

        var done = Assert.IsType<McpToolCallItem>(Assert.Single(resultEvents.OfType<StreamingResponseOutputItemDoneUpdate>()).Item);
        Assert.Equal(McpToolCallStatus.Completed, done.Status);
        Assert.Equal(item.ServerLabel, done.ServerLabel);
        Assert.Equal(item.ToolName, done.ToolName);
        Assert.Equal(item.ToolArguments.ToString(), done.ToolArguments.ToString());
        string expectedOutput = hasOutputs ? $"Done\n{ImageData}\n{reportUri}" : string.Empty;
        Assert.Equal(expectedOutput, done.ToolOutput);
        var replay = InputConverter.ConvertOutputItemsToMessages([done], stateBag);
        Assert.Collection(
            replay,
            message => Assert.Equal(replayedCall.CallId, Assert.IsType<McpServerToolCallContent>(Assert.Single(message.Contents)).CallId),
            message =>
            {
                var replayedResult = Assert.IsType<McpServerToolResultContent>(Assert.Single(message.Contents));
                Assert.Equal(replayedCall.CallId, replayedResult.CallId);
                Assert.Equal(expectedOutput, Assert.IsType<MeaiTextContent>(Assert.Single(replayedResult.Outputs!)).Text);
            });
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ToolApprovalRequest_NonFunctionToolCall_SkippedAsync()
    {
        // ToolCall implementations that aren't FunctionCallContent (e.g. raw MCP calls)
        // are intentionally NOT emitted — mirrors the OpenAI Hosting layer's behavior.
        var (stream, _) = CreateTestStream();
        var unknownTool = new RawToolCallContent("call_x");
        var approval = new ToolApprovalRequestContent("af_x", unknownTool);

        var update = new AgentResponseUpdate { Contents = [approval] };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        Assert.DoesNotContain(events.OfType<StreamingResponseOutputItemAddedUpdate>(),
            e => e.Item is McpToolCallApprovalRequestItem);

        // Defense in depth: only the terminal StreamingResponseCompletedUpdate should be emitted.
        // No spurious output-item-added/output-item-done events should leak for the
        // unsupported tool-call shape.
        Assert.Single(events);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[0]);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ToolApprovalResponse_NotReEmittedAsync()
    {
        var (stream, _) = CreateTestStream();
        var fc = new FunctionCallContent("call_1", "noop");
        var response = new ToolApprovalResponseContent("af_x", true, fc);

        var update = new AgentResponseUpdate { Contents = [response] };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        // Approval responses are inbound-only; output side should silently drop them
        // and emit only the terminal completed event.
        Assert.Single(events);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[0]);
    }

    // D1: WorkflowEvent in RawRepresentation but Contents is non-empty → fall through to content path.
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_WorkflowEventWithTextContent_FlowsThroughContentPathAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate
        {
            MessageId = "msg_workflow_text",
            RawRepresentation = new ExecutorInvokedEvent("exec_x", "invoked"),
            Contents = [new MeaiTextContent("payload from workflow event")],
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        // Content path must have been taken: a text-delta event must be emitted from the payload.
        Assert.Contains(events, e => e is StreamingResponseOutputTextDeltaUpdate);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_WorkflowEventWithErrorContent_EmitsFailedAsync()
    {
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate
        {
            RawRepresentation = new ExecutorFailedEvent("exec_y", new InvalidOperationException("boom")),
            Contents = [new ErrorContent("boom")],
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        // ErrorContent should drive a failed event rather than being swallowed by the workflow branch.
        Assert.Contains(events, e => e is StreamingResponseFailedUpdate);
    }

    #region url_citation annotation coverage

    /// <summary>A <see cref="MeaiTextContent"/> with a url_citation annotation emits a <see cref="StreamingResponseOutputTextAnnotationAddedUpdate"/>.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_TextWithUrlCitationAnnotation_EmitsAnnotationEventAsync()
    {
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            Url = new Uri("https://example.com/doc"),
            Title = "Example Document",
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 0, EndIndex = 5 }]
        };
        var textContent = new MeaiTextContent("Hello") { Annotations = [annotation] };
        var update = new AgentResponseUpdate { MessageId = "msg_1", Contents = [textContent] };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        var annotationEvent = Assert.Single(events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>());
        var urlCitation = Assert.IsType<UriCitationMessageAnnotation>(annotationEvent.Annotation);
        Assert.Equal(new Uri("https://example.com/doc"), urlCitation.Uri);
        Assert.Equal("Example Document", urlCitation.Title);
        Assert.Equal(0, urlCitation.StartIndex);
        Assert.Equal(5, urlCitation.EndIndex);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    /// <summary>An annotation-only update following text for the same message emits a url_citation event.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_AnnotationOnlyContentAfterText_EmitsAnnotationEventAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            Url = new Uri("https://example.com/doc"),
            Title = "Example Document",
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 0, EndIndex = 5 }]
        };
        var updates = new[]
        {
            new AgentResponseUpdate
            {
                MessageId = "msg_1",
                Contents = [new MeaiTextContent("Hello")]
            },
            new AgentResponseUpdate
            {
                MessageId = "msg_1",
                Contents = [new AIContent { Annotations = [annotation] }]
            },
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Assert
        var annotationEvent = Assert.Single(events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>());
        var urlCitation = Assert.IsType<UriCitationMessageAnnotation>(annotationEvent.Annotation);
        Assert.Equal(new Uri("https://example.com/doc"), urlCitation.Uri);
        Assert.Equal("Example Document", urlCitation.Title);
        Assert.Equal(0, urlCitation.StartIndex);
        Assert.Equal(5, urlCitation.EndIndex);

        var contentPartDone = Assert.Single(events.OfType<StreamingResponseContentPartDoneUpdate>());
        var donePart = contentPartDone.Part;
        Assert.Equal(ResponseContentPartKind.OutputText, donePart.Kind);
        Assert.IsType<UriCitationMessageAnnotation>(Assert.Single(donePart.OutputTextAnnotations));

        var outputItemDone = Assert.Single(events.OfType<StreamingResponseOutputItemDoneUpdate>());
        var doneMessage = Assert.IsAssignableFrom<MessageResponseItem>(outputItemDone.Item);
        var doneText = Assert.Single(doneMessage.Content);
        Assert.Equal(ResponseContentPartKind.OutputText, doneText.Kind);
        Assert.IsType<UriCitationMessageAnnotation>(Assert.Single(doneText.OutputTextAnnotations));
    }

    /// <summary>The same citation attached to text and a later annotation-only update is emitted once.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_DuplicateCitationAcrossContentUpdates_EmitsOnceAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            Url = new Uri("https://example.com/doc"),
            Title = "Example Document",
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 0, EndIndex = 5 }]
        };
        var updates = new[]
        {
            new AgentResponseUpdate
            {
                MessageId = "msg_1",
                Contents = [new MeaiTextContent("Hello") { Annotations = [annotation] }]
            },
            new AgentResponseUpdate
            {
                MessageId = "msg_1",
                Contents = [new AIContent { Annotations = [annotation] }]
            },
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Assert
        Assert.Single(events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>());
    }

    /// <summary>An annotation-only update for a different message is not attached to the open message.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_AnnotationForDifferentMessage_IsSkippedAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            Url = new Uri("https://example.com/doc"),
            Title = "Example Document",
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 0, EndIndex = 5 }]
        };
        var updates = new[]
        {
            new AgentResponseUpdate
            {
                MessageId = "msg_1",
                Contents = [new MeaiTextContent("Hello")]
            },
            new AgentResponseUpdate
            {
                MessageId = "msg_2",
                Contents = [new AIContent { Annotations = [annotation] }]
            },
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Assert
        Assert.Empty(events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>());
    }

    /// <summary>An annotation-only update without a message ID is not attached to the open message.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_AnnotationWithoutMessageId_IsSkippedAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            Url = new Uri("https://example.com/doc"),
            Title = "Example Document",
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 0, EndIndex = 5 }]
        };
        var updates = new[]
        {
            new AgentResponseUpdate
            {
                MessageId = "msg_1",
                Contents = [new MeaiTextContent("Hello")]
            },
            new AgentResponseUpdate
            {
                Contents = [new AIContent { Annotations = [annotation] }]
            },
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Assert
        Assert.Empty(events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>());
    }

    /// <summary>Generic updates without message IDs can attach annotations to the only open message.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_TextAndAnnotationWithoutMessageIds_EmitsAnnotationAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            Url = new Uri("https://example.com/doc"),
            Title = "Example Document",
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 0, EndIndex = 5 }]
        };
        var updates = new[]
        {
            new AgentResponseUpdate
            {
                Contents = [new MeaiTextContent("Hello")]
            },
            new AgentResponseUpdate
            {
                Contents = [new AIContent { Annotations = [annotation] }]
            },
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Assert
        Assert.Single(events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>());
    }

    /// <summary>OpenAI item IDs recover correlation when flattened message IDs are absent.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_OpenAIRawItemIds_EmitsAnnotationAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            Url = new Uri("https://example.com/doc"),
            Title = "Example Document",
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 0, EndIndex = 5 }]
        };
        var completedMessage = ResponseItem.CreateAssistantMessageItem("Hello");
        completedMessage.Id = "msg_raw";
        var updates = new[]
        {
            new AgentResponseUpdate
            {
                Contents = [new MeaiTextContent("Hello")],
                RawRepresentation = new ChatResponseUpdate
                {
                    RawRepresentation = new StreamingResponseOutputTextDeltaUpdate
                    {
                        ItemId = "msg_raw"
                    }
                }
            },
            new AgentResponseUpdate
            {
                Contents = [new AIContent { Annotations = [annotation] }],
                RawRepresentation = new ChatResponseUpdate
                {
                    RawRepresentation = new StreamingResponseOutputItemDoneUpdate
                    {
                        Item = completedMessage
                    }
                }
            },
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Assert
        Assert.Single(events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>());
    }

    /// <summary>The OpenAI annotation event item ID correlates annotation content when the flattened ID is absent.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_OpenAIRawAnnotationItemId_EmitsAnnotationAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            Url = new Uri("https://example.com/doc"),
            Title = "Example Document",
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 0, EndIndex = 5 }]
        };
        var updates = new[]
        {
            new AgentResponseUpdate
            {
                MessageId = "msg_raw",
                Contents = [new MeaiTextContent("Hello")]
            },
            new AgentResponseUpdate
            {
                Contents = [new AIContent { Annotations = [annotation] }],
                RawRepresentation = new ChatResponseUpdate
                {
                    RawRepresentation = new StreamingResponseOutputTextAnnotationAddedUpdate
                    {
                        ItemId = "msg_raw"
                    }
                }
            },
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Assert
        Assert.Single(events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>());
    }

    /// <summary>An annotation on non-text content is not attached to the open text message.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_AnnotationOnDataContent_IsSkippedAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            Url = new Uri("https://example.com/image"),
            Title = "Image source",
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 0, EndIndex = 5 }]
        };
        var updates = new[]
        {
            new AgentResponseUpdate
            {
                MessageId = "msg_1",
                Contents = [new MeaiTextContent("Hello")]
            },
            new AgentResponseUpdate
            {
                MessageId = "msg_1",
                Contents =
                [
                    new DataContent("data:image/png;base64,aWNv", "image/png")
                    {
                        Annotations = [annotation]
                    }
                ]
            },
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Assert
        Assert.Empty(events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>());
    }

    /// <summary>An annotation-only update without an open text message does not create a message.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_AnnotationWithoutOpenMessage_IsSkippedAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            Url = new Uri("https://example.com/doc"),
            Title = "Example Document",
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 0, EndIndex = 5 }]
        };
        var update = new AgentResponseUpdate
        {
            MessageId = "msg_1",
            Contents = [new AIContent { Annotations = [annotation] }]
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync([update]), stream))
        {
            events.Add(evt);
        }

        // Assert
        Assert.Single(events);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[0]);
    }

    /// <summary>An annotation-only file citation is emitted with its file metadata.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_AnnotationOnlyFileCitation_EmitsAnnotationEventAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            FileId = "file_123",
            Title = "report.pdf",
            RawRepresentation = new FileCitationMessageAnnotation("file_123", 2, "report.pdf")
        };
        var updates = new[]
        {
            new AgentResponseUpdate
            {
                MessageId = "msg_1",
                Contents = [new MeaiTextContent("See the report")]
            },
            new AgentResponseUpdate
            {
                MessageId = "msg_1",
                Contents = [new AIContent { Annotations = [annotation] }]
            },
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Assert
        var annotationEvent = Assert.Single(events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>());
        var fileCitation = Assert.IsType<FileCitationMessageAnnotation>(annotationEvent.Annotation);
        Assert.Equal("file_123", fileCitation.FileId);
        Assert.Equal(2L, fileCitation.Index);
        Assert.Equal("report.pdf", fileCitation.Filename);
    }

    /// <summary>An annotation-only file path is emitted with its file metadata.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_AnnotationOnlyFilePath_EmitsAnnotationEventAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            FileId = "file_123",
            RawRepresentation = new FilePathMessageAnnotation("file_123", 3)
        };
        var updates = new[]
        {
            new AgentResponseUpdate
            {
                MessageId = "msg_1",
                Contents = [new MeaiTextContent("Download the file")]
            },
            new AgentResponseUpdate
            {
                MessageId = "msg_1",
                Contents = [new AIContent { Annotations = [annotation] }]
            },
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Assert
        var annotationEvent = Assert.Single(events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>());
        var filePath = Assert.IsType<FilePathMessageAnnotation>(annotationEvent.Annotation);
        Assert.Equal("file_123", filePath.FileId);
        Assert.Equal(3L, filePath.Index);
    }

    /// <summary>An annotation-only container file citation is emitted with its container and span metadata.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_AnnotationOnlyContainerFileCitation_EmitsAnnotationEventAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            FileId = "file_123",
            Title = "chart.png",
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 4, EndIndex = 9 }],
            RawRepresentation = new ContainerFileCitationMessageAnnotation(
                "container_123",
                "file_123",
                4,
                9,
                "chart.png")
        };
        var updates = new[]
        {
            new AgentResponseUpdate
            {
                MessageId = "msg_1",
                Contents = [new MeaiTextContent("See chart")]
            },
            new AgentResponseUpdate
            {
                MessageId = "msg_1",
                Contents = [new AIContent { Annotations = [annotation] }]
            },
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Assert
        var annotationEvent = Assert.Single(events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>());
        var containerCitation = Assert.IsType<ContainerFileCitationMessageAnnotation>(annotationEvent.Annotation);
        Assert.Equal("container_123", containerCitation.ContainerId);
        Assert.Equal("file_123", containerCitation.FileId);
        Assert.Equal(4L, containerCitation.StartIndex);
        Assert.Equal(9L, containerCitation.EndIndex);
        Assert.Equal("chart.png", containerCitation.Filename);
    }

    /// <summary>Repeated file annotations are deduplicated without dropping a separate reference to the same file.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_DuplicateFileAnnotations_EmitsDistinctReferencesInOrderAsync()
    {
        // Arrange
        const string FileId = "file_123";
        const string Filename = "report.pdf";
        var (stream, _) = CreateTestStream();
        var text = new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("See the report and download it here.")] };
        AgentResponseUpdate firstReferences = References(
            new FileCitationMessageAnnotation(FileId, 2, Filename),
            new ContainerFileCitationMessageAnnotation("container_123", FileId, 4, 9, Filename),
            new FilePathMessageAnnotation(FileId, 3));
        AgentResponseUpdate repeatedReferences = References(
            new FileCitationMessageAnnotation(FileId, 2, Filename),
            new ContainerFileCitationMessageAnnotation("container_123", FileId, 4, 9, Filename),
            new FilePathMessageAnnotation(FileId, 3),
            new FileCitationMessageAnnotation(FileId, 7, Filename),
            new FilePathMessageAnnotation(FileId, 6),
            new FilePathMessageAnnotation("file_456", 3));

        // Act
        var events = await CollectAsync(stream, text, firstReferences, repeatedReferences);

        // Assert
        Assert.Collection(
            events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>().Select(e => e.Annotation),
            annotation => Assert.Equal(2L, Assert.IsType<FileCitationMessageAnnotation>(annotation).Index),
            annotation => Assert.Equal("container_123", Assert.IsType<ContainerFileCitationMessageAnnotation>(annotation).ContainerId),
            annotation => Assert.Equal(3L, Assert.IsType<FilePathMessageAnnotation>(annotation).Index),
            annotation => Assert.Equal(7L, Assert.IsType<FileCitationMessageAnnotation>(annotation).Index),
            annotation =>
            {
                var filePath = Assert.IsType<FilePathMessageAnnotation>(annotation);
                Assert.Equal(FileId, filePath.FileId);
                Assert.Equal(6L, filePath.Index);
            },
            annotation =>
            {
                var filePath = Assert.IsType<FilePathMessageAnnotation>(annotation);
                Assert.Equal("file_456", filePath.FileId);
                Assert.Equal(3L, filePath.Index);
            });

        static AgentResponseUpdate References(params object[] rawAnnotations) => new()
        {
            MessageId = "msg_1",
            Contents = [new AIContent { Annotations = rawAnnotations.Select(raw => (AIAnnotation)new CitationAnnotation { RawRepresentation = raw }).ToList() }],
        };
    }

    /// <summary>Container citations that differ in only one field must survive deduplication.</summary>
    [Theory]
    [InlineData("container_456", "file_123", 4, 9, "report.pdf")]
    [InlineData("container_123", "file_456", 4, 9, "report.pdf")]
    [InlineData("container_123", "file_123", 5, 9, "report.pdf")]
    [InlineData("container_123", "file_123", 4, 10, "report.pdf")]
    [InlineData("container_123", "file_123", 4, 9, "appendix.pdf")]
    public async Task ConvertUpdatesToEventsAsync_KeepsDistinctContainerCitationsAsync(string containerId, string fileId, int start, int end, string filename)
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var text = new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("See the attached reports.")] };
        var first = Update("container_123", "file_123", 4, 9, "report.pdf");
        var second = Update(containerId, fileId, start, end, filename);

        // Act
        var events = await CollectAsync(stream, text, first, second);

        // Assert
        var citations = events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>().Select(e => Assert.IsType<ContainerFileCitationMessageAnnotation>(e.Annotation));
        Assert.Equal(
            [("container_123", "file_123", 4, 9, "report.pdf"), (containerId, fileId, start, end, filename)],
            citations.Select(c => (c.ContainerId, c.FileId, c.StartIndex, c.EndIndex, c.Filename)));

        static AgentResponseUpdate Update(string container, string file, int firstIndex, int lastIndex, string name) => new()
        {
            MessageId = "msg_1",
            Contents = [new AIContent { Annotations = [new CitationAnnotation { RawRepresentation = new ContainerFileCitationMessageAnnotation(container, file, firstIndex, lastIndex, name) }] }],
        };
    }

    /// <summary>The content_part.done and output_item.done payloads carry the url_citation metadata, guarding against the empty-annotations regression where only the annotation.added event fires.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_TextWithUrlCitationAnnotation_DoneEventsCarryAnnotationMetadataAsync()
    {
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            Url = new Uri("https://example.com/doc"),
            Title = "Example Document",
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 0, EndIndex = 5 }]
        };
        var update = new AgentResponseUpdate
        {
            MessageId = "msg_1",
            Contents = [new MeaiTextContent("Hello") { Annotations = [annotation] }]
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        // content_part.done must serialize the annotation, not an empty array.
        var contentPartDone = Assert.Single(events.OfType<StreamingResponseContentPartDoneUpdate>());
        var donePart = contentPartDone.Part;
        Assert.Equal(ResponseContentPartKind.OutputText, donePart.Kind);
        var donePartCitation = Assert.IsType<UriCitationMessageAnnotation>(Assert.Single(donePart.OutputTextAnnotations));
        Assert.Equal(new Uri("https://example.com/doc"), donePartCitation.Uri);
        Assert.Equal("Example Document", donePartCitation.Title);

        // output_item.done message content must also carry the annotation.
        var outputItemDone = Assert.Single(events.OfType<StreamingResponseOutputItemDoneUpdate>());
        var doneMessage = Assert.IsAssignableFrom<MessageResponseItem>(outputItemDone.Item);
        var doneText = Assert.Single(doneMessage.Content);
        Assert.Equal(ResponseContentPartKind.OutputText, doneText.Kind);
        var doneTextCitation = Assert.IsType<UriCitationMessageAnnotation>(Assert.Single(doneText.OutputTextAnnotations));
        Assert.Equal(new Uri("https://example.com/doc"), doneTextCitation.Uri);
        Assert.Equal("Example Document", doneTextCitation.Title);
    }

    /// <summary>The annotation event must appear after the last text delta and before output_item.done.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_TextWithAnnotation_AnnotationOrderedAfterDeltaBeforeMessageDoneAsync()
    {
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            Url = new Uri("https://example.com/src"),
            Title = "Source",
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 10, EndIndex = 20 }]
        };
        var update = new AgentResponseUpdate
        {
            MessageId = "msg_1",
            Contents = [new MeaiTextContent("text with citation") { Annotations = [annotation] }]
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        var lastDeltaIdx = events.FindLastIndex(e => e is StreamingResponseOutputTextDeltaUpdate);
        var annotationIdx = events.FindIndex(e => e is StreamingResponseOutputTextAnnotationAddedUpdate);
        var messageDoneIdx = events.FindIndex(e => e is StreamingResponseOutputItemDoneUpdate);

        Assert.True(annotationIdx >= 0, "Expected StreamingResponseOutputTextAnnotationAddedUpdate");
        Assert.True(messageDoneIdx >= 0, "Expected StreamingResponseOutputItemDoneUpdate");
        Assert.True(lastDeltaIdx < annotationIdx, "Annotation must come after last text delta");
        Assert.True(annotationIdx < messageDoneIdx, "Annotation must come before output_item.done");
    }

    /// <summary>Multiple annotations on one <see cref="MeaiTextContent"/> all emit events, in order.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_TextWithMultipleAnnotations_EmitsAllAnnotationsAsync()
    {
        var (stream, _) = CreateTestStream();
        var ann1 = new CitationAnnotation
        {
            Url = new Uri("https://a.example.com"),
            Title = "A",
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 0, EndIndex = 10 }]
        };
        var ann2 = new CitationAnnotation
        {
            Url = new Uri("https://b.example.com"),
            Title = "B",
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 20, EndIndex = 30 }]
        };
        var update = new AgentResponseUpdate
        {
            MessageId = "msg_1",
            Contents = [new MeaiTextContent("text") { Annotations = [ann1, ann2] }]
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        var annotationEvents = events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>().ToList();
        Assert.Equal(2, annotationEvents.Count);
        var first = Assert.IsType<UriCitationMessageAnnotation>(annotationEvents[0].Annotation);
        Assert.Equal("A", first.Title);
        var second = Assert.IsType<UriCitationMessageAnnotation>(annotationEvents[1].Annotation);
        Assert.Equal("B", second.Title);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    /// <summary>Annotations on a <see cref="MeaiTextContent"/> across multiple streaming updates are all accumulated.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_AnnotationsAcrossMultipleUpdates_AccumulatesAllAsync()
    {
        var (stream, _) = CreateTestStream();
        var ann1 = new CitationAnnotation
        {
            Url = new Uri("https://first.example.com"),
            Title = "First",
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 0, EndIndex = 5 }]
        };
        var ann2 = new CitationAnnotation
        {
            Url = new Uri("https://second.example.com"),
            Title = "Second",
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 6, EndIndex = 11 }]
        };
        var updates = new[]
        {
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("Hello") { Annotations = [ann1] }] },
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent(" world") { Annotations = [ann2] }] },
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        var annotationEvents = events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>().ToList();
        Assert.Equal(2, annotationEvents.Count);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    [Theory]
    [InlineData("")]
    [InlineData("Prefix ")]
    [InlineData("\U0001F600 ")]
    public async Task ConvertUpdatesToEventsAsync_CompletedTextParts_OffsetsCitationSpansAsync(string prefix)
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            Url = new Uri("https://example.com/doc"),
            Title = "Document",
            AnnotatedRegions =
            [
                new TextSpanAnnotatedRegion { StartIndex = 0, EndIndex = 5 },
                new TextSpanAnnotatedRegion { StartIndex = 6, EndIndex = 11 }
            ]
        };
        var text = new MeaiTextContent("Hello world") { Annotations = [annotation] };
        var response = new AgentResponse(new ChatMessage(ChatRole.Assistant,
            [new MeaiTextContent(prefix), text, text])
        { MessageId = "msg_1" });

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(response.ToAgentResponseUpdates()), stream))
        {
            events.Add(evt);
        }

        // Assert
        var citations = events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>()
            .Select(evt => Assert.IsType<UriCitationMessageAnnotation>(evt.Annotation)).ToList();
        Assert.Equal(4, citations.Count);
        var donePart = Assert.Single(events.OfType<StreamingResponseContentPartDoneUpdate>()).Part;
        Assert.Equal(ResponseContentPartKind.OutputText, donePart.Kind);
        Assert.Equal(prefix + "Hello worldHello world", donePart.Text);
        Assert.Equal(4, donePart.OutputTextAnnotations.Count);
        for (int i = 0; i < citations.Count; i++)
        {
            int expectedStart = prefix.Length + (i / 2 * text.Text.Length) + (i % 2 * 6);
            Assert.Equal(expectedStart, citations[i].StartIndex);
            Assert.Equal(expectedStart + 5, citations[i].EndIndex);
            Assert.Equal(i % 2 == 0 ? "Hello" : "world",
                donePart.Text.Substring(citations[i].StartIndex, citations[i].EndIndex - citations[i].StartIndex));
        }

        var doneMessage = Assert.IsAssignableFrom<MessageResponseItem>(Assert.Single(events.OfType<StreamingResponseOutputItemDoneUpdate>()).Item);
        Assert.Equal(4, Assert.Single(doneMessage.Content).OutputTextAnnotations.Count);
        Assert.Equal(0, Assert.IsType<TextSpanAnnotatedRegion>(annotation.AnnotatedRegions![0]).StartIndex);
        Assert.Equal(6, Assert.IsType<TextSpanAnnotatedRegion>(annotation.AnnotatedRegions[1]).StartIndex);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ConvertUpdatesToEventsAsync_StreamingCitationAfterEarlierText_PreservesSpanAsync(bool annotationOnly)
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            Url = new Uri("https://example.com/doc"),
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 6, EndIndex = 11 }]
        };
        var updates = new List<AgentResponseUpdate>
        {
            new() { MessageId = "msg_1", Contents = [new MeaiTextContent("Hello ")] },
            new()
            {
                MessageId = "msg_1",
                Contents = [new MeaiTextContent("world") { Annotations = annotationOnly ? null : [annotation] }]
            }
        };
        if (annotationOnly)
        {
            updates.Add(new() { MessageId = "msg_1", Contents = [new AIContent { Annotations = [annotation] }] });
        }

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        // Assert
        var citation = Assert.IsType<UriCitationMessageAnnotation>(Assert.Single(events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>()).Annotation);
        Assert.Equal(6, citation.StartIndex);
        Assert.Equal(11, citation.EndIndex);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ConvertUpdatesToEventsAsync_StreamingTextParts_PreservesSpanAsync(bool wrapChatUpdate)
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            Url = new Uri("https://example.com/doc"),
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 6, EndIndex = 11 }]
        };
        var rawUpdate = new StreamingResponseOutputTextDeltaUpdate
        {
            ItemId = "msg_1",
            Delta = "Hello world",
            OutputIndex = 0,
            ContentIndex = 0
        };
        var update = new AgentResponseUpdate
        {
            MessageId = "msg_1",
            Contents = [new MeaiTextContent("Hello "), new MeaiTextContent("world") { Annotations = [annotation] }],
            RawRepresentation = wrapChatUpdate ? new ChatResponseUpdate { RawRepresentation = rawUpdate } : rawUpdate
        };

        // Act
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        // Assert
        var citation = Assert.IsType<UriCitationMessageAnnotation>(Assert.Single(events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>()).Annotation);
        Assert.Equal(6, citation.StartIndex);
        Assert.Equal(11, citation.EndIndex);
    }

    /// <summary>A <see cref="CitationAnnotation"/> without a URL is skipped (no annotation event emitted).</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_CitationAnnotationWithoutUrl_IsSkippedAsync()
    {
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            Url = null,
            Title = "No URL",
            AnnotatedRegions = [new TextSpanAnnotatedRegion { StartIndex = 0, EndIndex = 5 }]
        };
        var update = new AgentResponseUpdate
        {
            MessageId = "msg_1",
            Contents = [new MeaiTextContent("text") { Annotations = [annotation] }]
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        Assert.Empty(events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>());
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    /// <summary>A <see cref="CitationAnnotation"/> without a <see cref="TextSpanAnnotatedRegion"/> is skipped.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_CitationAnnotationWithoutRegions_IsSkippedAsync()
    {
        var (stream, _) = CreateTestStream();
        var annotation = new CitationAnnotation
        {
            Url = new Uri("https://example.com"),
            Title = "No Regions",
            AnnotatedRegions = null
        };
        var update = new AgentResponseUpdate
        {
            MessageId = "msg_1",
            Contents = [new MeaiTextContent("text") { Annotations = [annotation] }]
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        Assert.Empty(events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>());
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    /// <summary>A non-<see cref="CitationAnnotation"/> in Annotations is silently skipped.</summary>
    [Fact]
    public async Task ConvertUpdatesToEventsAsync_NonCitationAnnotation_IsSkippedAsync()
    {
        var (stream, _) = CreateTestStream();
        var rawAnnotation = new AIAnnotation(); // base type, not a CitationAnnotation
        var update = new AgentResponseUpdate
        {
            MessageId = "msg_1",
            Contents = [new MeaiTextContent("text") { Annotations = [rawAnnotation] }]
        };

        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(new[] { update }), stream))
        {
            events.Add(evt);
        }

        Assert.Empty(events.OfType<StreamingResponseOutputTextAnnotationAddedUpdate>());
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    #endregion

    #region Computer tool items

    private const string ModelComputerCallId = "cu_model_item_1";

    // Shape the service returns for the GA tool: an ordered actions batch, and neither "action" nor "pending_safety_checks".
    private const string GaComputerCallJson =
        "{\"type\":\"computer_call\",\"id\":\"" + ModelComputerCallId + "\",\"call_id\":\"call_cu_1\"," +
        "\"actions\":[{\"type\":\"click\",\"button\":\"left\",\"x\":10,\"y\":20},{\"type\":\"type\",\"text\":\"penguin\"}]," +
        "\"status\":\"completed\"}";

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_GaComputerCall_EmitsComputerCallWithActionsAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate { Contents = [ModelComputerCall(GaComputerCallJson)] };

        // Act
        var events = await CollectAsync(stream, update);

        // Assert
        var added = Assert.IsAssignableFrom<ComputerCallResponseItem>(Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>()).Item);
        var done = Assert.IsAssignableFrom<ComputerCallResponseItem>(Assert.Single(events.OfType<StreamingResponseOutputItemDoneUpdate>()).Item);

        // AgentServer requires its own item id format and does not stamp one on EmitAdded, so the builder id is used
        // while the model's call_id is kept for the caller to answer with.
        Assert.Equal(added.Id, done.Id);
        Assert.StartsWith("cu_", done.Id, StringComparison.Ordinal);
        Assert.NotEqual(ModelComputerCallId, done.Id);
        Assert.Equal("call_cu_1", done.CallId);
        Assert.Null(done.Action);
        Assert.Equal(ComputerCallStatus.Completed, done.Status);

        string json = ModelReaderWriter.Write(done, ModelReaderWriterOptions.Json, OpenAIContext.Default).ToString();
        Assert.Contains("\"actions\":[{\"type\":\"click\"", json);
        Assert.DoesNotContain("\"action\":", json);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[^1]);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_GaComputerCallWithAgentReference_PreservesAutoStampsAsync()
    {
        // Arrange
        var mockContext = new Mock<ResponseContext>("resp_" + new string('0', 46)) { CallBase = true };
        var request = new CreateResponseOptions { Model = "test-model" };
        request.AgentReference = new Azure.AI.Extensions.OpenAI.AgentReference("ga-computer-agent");
        var stream = new ResponseEventStream(mockContext.Object, request);
        var update = new AgentResponseUpdate { Contents = [ModelComputerCall(GaComputerCallJson)] };

        // Act
        var events = await CollectAsync(stream, update);

        // Assert
        var done = Assert.IsAssignableFrom<ComputerCallResponseItem>(Assert.Single(events.OfType<StreamingResponseOutputItemDoneUpdate>()).Item);
        using var doc = System.Text.Json.JsonDocument.Parse(
            ModelReaderWriter.Write(done, ModelReaderWriterOptions.Json, OpenAIContext.Default).ToString());
        Assert.Equal("resp_" + new string('0', 46), doc.RootElement.GetProperty("response_id").GetString());
        Assert.Equal("ga-computer-agent", doc.RootElement.GetProperty("agent_reference").GetProperty("name").GetString());
        Assert.False(doc.RootElement.TryGetProperty("action", out _));
        Assert.True(doc.RootElement.TryGetProperty("actions", out _));
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_PreviewComputerCall_EmitsSingleActionAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate
        {
            Contents =
            [
                ModelComputerCall(
                    "{\"type\":\"computer_call\",\"id\":\"cu_preview_1\",\"call_id\":\"call_preview_1\"," +
                    "\"action\":{\"type\":\"click\",\"button\":\"left\",\"x\":10,\"y\":20}," +
                    "\"pending_safety_checks\":[],\"status\":\"completed\"}")
            ],
        };

        // Act
        var events = await CollectAsync(stream, update);

        // Assert
        var done = Assert.IsType<ComputerCallResponseItem>(Assert.Single(events.OfType<StreamingResponseOutputItemDoneUpdate>()).Item);
        Assert.Equal("call_preview_1", done.CallId);
        Assert.NotNull(done.Action);
        string doneJson = ModelReaderWriter.Write(done, ModelReaderWriterOptions.Json, OpenAIContext.Default).ToString();
        Assert.Contains("\"action\":{\"type\":\"click\"", doneJson);
        Assert.DoesNotContain("\"actions\"", doneJson);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ComputerCallClosesOpenMessageAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var updates = new[]
        {
            new AgentResponseUpdate { MessageId = "msg_1", Contents = [new MeaiTextContent("Let me look.")] },
            new AgentResponseUpdate { Contents = [ModelComputerCall(GaComputerCallJson)] },
        };

        // Act
        var events = await CollectAsync(stream, updates);

        // Assert: the message is completed before the computer call starts.
        int messageDone = events.FindIndex(e => e is StreamingResponseOutputItemDoneUpdate { Item: MessageResponseItem });
        int computerAdded = events.FindIndex(e => e is StreamingResponseOutputItemAddedUpdate { Item: ComputerCallResponseItem });
        Assert.True(messageDone >= 0, "The open message was not closed.");
        Assert.True(computerAdded > messageDone, "The computer call must start after the open message is closed.");
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_AgentProducedComputerCallOutput_EmitsComputerCallOutputAsync()
    {
        // Arrange: an agent that runs the actions itself yields the output alongside the call.
        var (stream, _) = CreateTestStream();
        var output = Assert.IsType<ComputerCallOutputResponseItem>(ReadOpenAIItem(
            "{\"type\":\"computer_call_output\",\"call_id\":\"call_cu_1\"," +
            "\"output\":{\"type\":\"computer_screenshot\",\"image_url\":\"data:image/png;base64,iVBORw0KGgo=\",\"detail\":\"original\"}}"));
        var update = new AgentResponseUpdate { Contents = [new ToolResultContent("call_cu_1") { RawRepresentation = output }] };

        // Act
        var events = await CollectAsync(stream, update);

        // Assert
        var added = Assert.IsType<ComputerCallOutputResponseItem>(Assert.Single(events.OfType<StreamingResponseOutputItemAddedUpdate>()).Item);
        var done = Assert.IsType<ComputerCallOutputResponseItem>(Assert.Single(events.OfType<StreamingResponseOutputItemDoneUpdate>()).Item);
        Assert.Equal(added.Id, done.Id);
        Assert.False(string.IsNullOrEmpty(done.Id));
        Assert.Equal("call_cu_1", done.CallId);
        string doneJson = ModelReaderWriter.Write(done, ModelReaderWriterOptions.Json, OpenAIContext.Default).ToString();
        Assert.Contains("\"type\":\"computer_screenshot\"", doneJson);
        Assert.Contains("\"image_url\":\"data:image/png;base64,iVBORw0KGgo=\"", doneJson);
        Assert.Contains("\"detail\":\"original\"", doneJson);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ComputerCallWithEmptyCallId_IsSkippedAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var item = ReadOpenAIItem(GaComputerCallJson);
        var update = new AgentResponseUpdate { Contents = [new ToolCallContent(string.Empty) { RawRepresentation = item }] };

        // Act
        var events = await CollectAsync(stream, update);

        // Assert: same rule as function calls, a call without an id cannot be answered.
        Assert.Single(events);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[0]);
    }

    [Fact]
    public async Task ConvertUpdatesToEventsAsync_ToolCallWithoutComputerItem_IsSkippedAsync()
    {
        // Arrange
        var (stream, _) = CreateTestStream();
        var update = new AgentResponseUpdate { Contents = [new ToolCallContent("call_other")] };

        // Act
        var events = await CollectAsync(stream, update);

        // Assert: only computer calls are mapped; other hosted tool calls keep being skipped.
        Assert.Single(events);
        Assert.IsType<StreamingResponseCompletedUpdate>(events[0]);
    }

    private static ToolCallContent ModelComputerCall(string json)
    {
        // Mirrors what the MEAI OpenAI Responses client yields for a streamed computer_call.
        var item = Assert.IsType<ComputerCallResponseItem>(ReadOpenAIItem(json));
        return new ToolCallContent(item.CallId) { RawRepresentation = item };
    }

    private static ResponseItem ReadOpenAIItem(string json) =>
        ModelReaderWriter.Read<ResponseItem>(BinaryData.FromString(json), ModelReaderWriterOptions.Json)!;

    private static async Task<List<StreamingResponseUpdate>> CollectAsync(ResponseEventStream stream, params AgentResponseUpdate[] updates)
    {
        var events = new List<StreamingResponseUpdate>();
        await foreach (var evt in OutputConverter.ConvertUpdatesToEventsAsync(ToAsync(updates), stream))
        {
            events.Add(evt);
        }

        return events;
    }

    #endregion

    private sealed class RawToolCallContent : ToolCallContent
    {
        public RawToolCallContent(string callId) : base(callId) { }
    }

    private static async IAsyncEnumerable<T> ToAsync<T>(IEnumerable<T> source)
    {
        foreach (var item in source)
        {
            yield return item;
        }

        await Task.CompletedTask;
    }
}
