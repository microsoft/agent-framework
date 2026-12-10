// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.IO;
using System.IO.Compression;
using System.IO.Pipelines;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Net.Sockets;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Threading;
using System.Threading.Tasks;
using Aspire.Hosting.ApplicationModel;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting.Server;
using Microsoft.AspNetCore.Hosting.Server.Features;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Logging.Abstractions;

namespace Aspire.Hosting.AgentFramework.DevUI.UnitTests;

/// <summary>
/// Regression tests for forwarding Aspire Dashboard traces to DevUI.
/// </summary>
public class AspireDashboardTracingTests
{
    [Theory]
    [InlineData("{\"id\":\"resp_valid\",\"output\":[]}", "resp_valid")]
    [InlineData("{\"output\":[{\"id\":\"nested\"}],\"id\":\"resp_outer\"}", "resp_outer")]
    [InlineData("{\"output\":[{\"id\":\"nested\"}]}", null)]
    [InlineData("{\"id\":\"resp_invalid\",not-json}", null)]
    [InlineData("{\"id\":\"resp_incomplete\"", null)]
    [InlineData("[{\"id\":\"resp_array\"}]", null)]
    [InlineData("{\"id\":42}", null)]
    [InlineData("{\"id\":\"\"}", null)]
    public void JsonResponseIdCapture_FragmentedBody_OnlyCapturesValidTopLevelId(string json, string? expectedId)
    {
        // Arrange
        var capture = new JsonResponseIdCapture();

        // Act
        foreach (var value in Encoding.UTF8.GetBytes(json))
        {
            capture.Append([value]);
        }

        // Assert
        Assert.Equal(expectedId, capture.Complete());
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public void JsonResponseIdCapture_LargeBody_OnlyCapturesIdWithinBoundedPrefix(bool idBeforeOutput)
    {
        // Arrange
        var capture = new JsonResponseIdCapture();
        var output = new string('x', 2 * 1024 * 1024);
        var json = idBeforeOutput
            ? $"{{\"id\":\"resp_large\",\"output\":\"{output}\"}}"
            : $"{{\"output\":\"{output}\",\"id\":\"resp_large\"}}";
        var bytes = Encoding.UTF8.GetBytes(json);

        // Act
        for (var offset = 0; offset < bytes.Length; offset += 1024)
        {
            capture.Append(bytes.AsSpan(offset, Math.Min(1024, bytes.Length - offset)));
        }

        // Assert
        Assert.Equal(idBeforeOutput ? "resp_large" : null, capture.Complete());
    }

    [Fact]
    public async Task CopyResponseAsync_LargeBody_ForwardsPrefixBeforeReturningIdAsync()
    {
        // Arrange
        var pipe = new Pipe();
        using var response = new HttpResponseMessage(HttpStatusCode.OK) { Content = new StreamContent(pipe.Reader.AsStream()) };
        using var output = new MemoryStream();
        var context = new DefaultHttpContext();
        context.Response.Body = output;
        var prefix = "{\"id\":\"resp_copy\",\"output\":\""u8.ToArray();
        var suffix = Encoding.UTF8.GetBytes(new string('x', 2 * 1024 * 1024) + "\"}");
        await pipe.Writer.WriteAsync(prefix);

        // Act
#pragma warning disable CA2025 // The copy intentionally overlaps producer writes and is awaited in finally before disposal.
        var copy = DevUIAggregatorHostedService.CopyResponseAsync(response, context, captureResponseId: true);
#pragma warning restore CA2025
        string? responseId;
        try
        {
            // The backend is still open: forwarding must already have started, but no ID can be returned yet.
            Assert.False(copy.IsCompleted);
            Assert.Equal(prefix, output.ToArray());
            await pipe.Writer.WriteAsync(suffix);
        }
        finally
        {
            await pipe.Writer.CompleteAsync();
            responseId = await copy;
        }

        // Assert
        Assert.Equal("resp_copy", responseId);
        Assert.Equal(prefix.Concat(suffix), output.ToArray());
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task CopyResponseAsync_InterruptedBody_DoesNotReturnCapturedIdAsync(bool cancelRequest)
    {
        // Arrange
        var pipe = new Pipe();
        using var response = new HttpResponseMessage(HttpStatusCode.OK) { Content = new StreamContent(pipe.Reader.AsStream()) };
        using var output = new MemoryStream();
        using var cancellation = new CancellationTokenSource();
        var context = new DefaultHttpContext { RequestAborted = cancellation.Token };
        context.Response.Body = output;
        var prefix = "{\"id\":\"resp_interrupted\","u8.ToArray();
        await pipe.Writer.WriteAsync(prefix);
#pragma warning disable CA2025 // The interrupted copy is awaited in finally before disposing the response.
        var copy = DevUIAggregatorHostedService.CopyResponseAsync(response, context, captureResponseId: true);
#pragma warning restore CA2025

        // Act / Assert
        try
        {
            Assert.False(copy.IsCompleted);
            Assert.Equal(prefix, output.ToArray());
            if (cancelRequest)
            {
                cancellation.Cancel();
                await Assert.ThrowsAnyAsync<OperationCanceledException>(() => copy);
            }
            else
            {
                await pipe.Writer.CompleteAsync(new IOException("The backend disconnected."));
                await Assert.ThrowsAsync<IOException>(() => copy);
            }
        }
        finally
        {
            cancellation.Cancel();
            await pipe.Writer.CompleteAsync();
            await Record.ExceptionAsync(async () => await copy);
        }
    }

    [Fact]
    public void SseResponseIdCapture_FragmentedResponseCreatedEvent_CapturesResponseId()
    {
        // Arrange
        var capture = new SseResponseIdCapture();

        // Act
        capture.Append(Encoding.UTF8.GetBytes("data: {\"type\":\"response.cre"));
        capture.Append(Encoding.UTF8.GetBytes("ated\",\"response\":{\"id\":\"resp_123\"}}\r"));
        capture.Append(Encoding.UTF8.GetBytes("\n\r\ndata: [DONE]\n\n"));

        // Assert
        Assert.Equal("resp_123", capture.ResponseId);
    }

    [Fact]
    public void SseResponseIdCapture_MalformedEvent_DoesNotDiscardLaterValidEvent()
    {
        // Arrange
        var capture = new SseResponseIdCapture();

        // Act
        capture.Append(Encoding.UTF8.GetBytes("data: {not-json}\n\n"));
        capture.Append(Encoding.UTF8.GetBytes("data: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_valid\"}}\n\n"));

        // Assert
        Assert.Equal("resp_valid", capture.ResponseId);
    }

    [Fact]
    public void SseResponseIdCapture_MalformedEventAfterResponseId_DoesNotCaptureInvalidId()
    {
        // Arrange
        var capture = new SseResponseIdCapture();

        // Act
        capture.Append(Encoding.UTF8.GetBytes("data: {\"response\":{\"id\":\"resp_invalid\"},not-json}\n\n"));
        capture.Append(Encoding.UTF8.GetBytes("data: {\"response\":{\"id\":\"resp_valid\"}}\n\n"));

        // Assert
        Assert.Equal("resp_valid", capture.ResponseId);
    }

    [Fact]
    public void SseResponseIdCapture_NestedResponseIdTakesPriorityOverDirectFallback()
    {
        // Arrange
        var capture = new SseResponseIdCapture();

        // Act
        capture.Append(Encoding.UTF8.GetBytes(
            "data: {\"response\":{\"id\":\"resp_nested\"},\"id\":\"resp_direct\"}\n\n"));

        // Assert
        Assert.Equal("resp_nested", capture.ResponseId);
    }

    [Fact]
    public void SseResponseIdCapture_OversizedFragmentedResponseCreatedEvent_CapturesResponseId()
    {
        // Arrange
        var capture = new SseResponseIdCapture();
        var oversizedEvent = Encoding.UTF8.GetBytes(
            $"data: {{\"type\":\"response.created\",\"response\":{{\"id\":\"resp_oversized\",\"instructions\":\"{new string('x', 80 * 1024)}\"}}}}\n\n");

        // Act
        for (var offset = 0; offset < oversizedEvent.Length; offset += 1024)
        {
            capture.Append(oversizedEvent.AsSpan(offset, Math.Min(1024, oversizedEvent.Length - offset)));
        }

        // Assert
        Assert.Equal("resp_oversized", capture.ResponseId);
    }

    [Fact]
    public void SseResponseIdCapture_StreamWithNonResponseEvents_KeepsFirstResponseId()
    {
        // Arrange
        var capture = new SseResponseIdCapture();

        // Act
        capture.Append("""
            : keep-alive
            data: {"type":"response.output_item.added","id":"item_1","item":{"id":"resp_not_top_level"}}


            """u8);
        Assert.Null(capture.ResponseId);
        capture.Append("data:{\"type\":\"response.completed\",\"id\":\"resp_first\"}\n\ndata: {\"response\":{\"id\":\"resp_second\"}}\n\n"u8);
        capture.Append("data: {\"response\":{\"id\":\"resp_third\"}}\n\n"u8);

        // Assert
        Assert.Equal("resp_first", capture.ResponseId);
    }

    [Fact]
    public void SseResponseIdCapture_StreamWithNoResponseId_LeavesCaptureEmpty()
    {
        // Arrange
        var capture = new SseResponseIdCapture();

        // Act
        capture.Append("data: {\"type\":\"response.output_text.delta\",\"delta\":\"hello\"}\n\ndata: [DONE]\n\n"u8);

        // Assert
        Assert.Null(capture.ResponseId);
    }

    [Theory]
    [InlineData("\",\"id\":\"resp_too_late\"}}")] // Completes a valid but oversized response event.
    [InlineData("data: {\"response\":{\"id\":\"resp_in_tail\"}}")] // Looks like an event but is still part of the oversized line.
    public void SseResponseIdCapture_FragmentedOversizedEvent_ResumesOnNextEvent(string oversizedTail)
    {
        // Arrange
        var capture = new SseResponseIdCapture();
        const int OverflowByteCount = (64 * 1024) + 1;
        const string Prefix = "data: {\"response\":{\"instructions\":\"";
        var instructions = new string('x', OverflowByteCount - Prefix.Length);

        // Act
        capture.Append(Encoding.UTF8.GetBytes(Prefix + instructions));
        capture.Append(Encoding.UTF8.GetBytes(oversizedTail + "\n\ndata: {\"response\":{\"id\":\"resp_completed\"}}\n\n"));

        // Assert
        Assert.Equal("resp_completed", capture.ResponseId);
    }

    [Fact]
    public void ConvertToTraceEvents_OtlpSpan_PreservesHierarchyTimingAttributesAndError()
    {
        // Arrange
        using var document = JsonDocument.Parse("""
            {
              "resourceSpans": [{
                "scopeSpans": [{
                  "spans": [{
                    "traceId": "00112233445566778899aabbccddeeff",
                    "spanId": "0011223344556677",
                    "parentSpanId": "8899aabbccddeeff",
                    "name": "invoke_agent",
                    "startTimeUnixNano": "1000000000",
                    "endTimeUnixNano": "2500000000",
                    "attributes": [
                      {"key": "gen_ai.usage.input_tokens", "value": {"intValue": "12"}},
                      {"key": "agent.name", "value": {"stringValue": "writer"}},
                      {"key": "cached", "value": {"boolValue": true}}
                    ],
                    "status": {"code": 2, "message": "model failed"},
                    "events": [{
                      "name": "exception",
                      "timeUnixNano": "2000000000",
                      "attributes": [{"key": "exception.type", "value": {"stringValue": "System.Exception"}}]
                    }]
                  }]
                }]
              }]
            }
            """);

        // Act
        var events = AspireDashboardTraceClient.ConvertToTraceEvents(
            document.RootElement,
            responseId: "resp_123",
            entityId: "writer-service/writer");

        // Assert
        var traceEvent = Assert.Single(events);
        Assert.Equal("response.trace.completed", traceEvent["type"]?.GetValue<string>());

        var data = traceEvent["data"]!.AsObject();
        Assert.Equal("trace_span", data["type"]?.GetValue<string>());
        Assert.Equal("00112233445566778899aabbccddeeff", data["trace_id"]?.GetValue<string>());
        Assert.Equal("0011223344556677", data["span_id"]?.GetValue<string>());
        Assert.Equal("8899aabbccddeeff", data["parent_span_id"]?.GetValue<string>());
        Assert.Equal("invoke_agent", data["operation_name"]?.GetValue<string>());
        Assert.Equal(1.0, data["start_time"]?.GetValue<double>());
        Assert.Equal(2.5, data["end_time"]?.GetValue<double>());
        Assert.Equal(1500.0, data["duration_ms"]?.GetValue<double>());
        Assert.Equal("ERROR", data["status"]?.GetValue<string>());
        Assert.Equal("model failed", data["error"]?.GetValue<string>());
        Assert.Equal("resp_123", data["response_id"]?.GetValue<string>());
        Assert.Equal("writer-service/writer", data["entity_id"]?.GetValue<string>());

        var attributes = data["attributes"]!.AsObject();
        Assert.Equal(12, attributes["gen_ai.usage.input_tokens"]?.GetValue<long>());
        Assert.Equal("writer", attributes["agent.name"]?.GetValue<string>());
        Assert.True(attributes["cached"]?.GetValue<bool>());

        var spanEvent = Assert.Single(data["events"]!.AsArray())!.AsObject();
        Assert.Equal("exception", spanEvent["name"]?.GetValue<string>());
        Assert.Equal(2.0, spanEvent["timestamp"]?.GetValue<double>());
        Assert.Equal(
            "System.Exception",
            spanEvent["attributes"]?["exception.type"]?.GetValue<string>());
    }

    [Fact]
    public void ConvertToTraceEvents_UnsetStatuses_UseFrontendContractValue()
    {
        // Arrange
        using var document = JsonDocument.Parse("""
            {
              "resourceSpans": [{
                "scopeSpans": [{
                  "spans": [{
                    "traceId": "00112233445566778899aabbccddeeff",
                    "spanId": "0011223344556677",
                    "name": "invoke_agent"
                  }, {
                    "traceId": "00112233445566778899aabbccddeeff",
                    "spanId": "8899aabbccddeeff",
                    "name": "invoke_tool",
                    "status": {"code": 0}
                  }]
                }]
              }]
            }
            """);

        // Act
        var events = AspireDashboardTraceClient.ConvertToTraceEvents(
            document.RootElement,
            responseId: "resp_123",
            entityId: "writer-service/writer");

        // Assert
        Assert.Equal(2, events.Count);
        Assert.All(events, traceEvent =>
            Assert.Equal("StatusCode.UNSET", traceEvent["data"]?["status"]?.GetValue<string>()));
    }

    [Fact]
    public void ConvertToTraceEvents_MixedSpanEntries_PreservesNumericAndStructuredAttributes()
    {
        // Arrange
        using var document = JsonDocument.Parse("""
            {
              "resourceSpans": [
                {"resource": {}},
                {"scopeSpans": [
                  {"scope": {"name": "empty"}},
                  {"spans": [
                    {"traceId": "trace", "name": "missing_span_id"},
                    {
                      "traceId": "trace", "spanId": "span", "name": "invoke_agent",
                      "startTimeUnixNano": 1000000000, "endTimeUnixNano": 1250000000,
                      "status": {"code": 1},
                      "attributes": [
                        {"key": "count", "value": {"intValue": 42}},
                        {"key": "score", "value": {"doubleValue": 0.75}},
                        {"key": "labels", "value": {"arrayValue": {"values": [{"stringValue": "draft"}]}}}
                      ]
                    }
                  ]}
                ]}
              ]
            }
            """);

        // Act
        var events = AspireDashboardTraceClient.ConvertToTraceEvents(document.RootElement, "resp_123", "writer");

        // Assert
        var data = Assert.Single(events)["data"]!.AsObject();
        Assert.Equal("OK", data["status"]?.GetValue<string>());
        Assert.Equal(250, data["duration_ms"]?.GetValue<double>());
        var attributes = data["attributes"]!.AsObject();
        Assert.Equal(42, attributes["count"]?.GetValue<long>());
        Assert.Equal(0.75, attributes["score"]?.GetValue<double>());
        Assert.Equal("draft", attributes["labels"]?["arrayValue"]?["values"]?[0]?["stringValue"]?.GetValue<string>());
    }

    /// <summary>Incomplete OTLP attributes are skipped without losing the complete attributes on the same span.</summary>
    [Fact]
    public void ConvertToTraceEvents_PartialAttributes_PreservesCompleteEntries()
    {
        // Arrange
        using var document = JsonDocument.Parse("""
            {
              "resourceSpans": [{"scopeSpans": [{"spans": [{
                "traceId": "trace", "spanId": "span", "name": "invoke_agent",
                "status": {},
                "attributes": [
                  {"value": {"stringValue": "unlabeled"}},
                  {"key": "missing"},
                  {"key": "not-an-object", "value": null},
                  {"key": "large-count", "value": {"intValue": "9223372036854775808"}},
                  {"key": "cached", "value": {"boolValue": false}}
                ]
              }]}]}]
            }
            """);

        // Act
        var events = AspireDashboardTraceClient.ConvertToTraceEvents(document.RootElement, "resp_123", "writer");

        // Assert
        var data = Assert.IsType<JsonObject>(Assert.Single(events)["data"]);
        Assert.Equal("StatusCode.UNSET", data["status"]?.GetValue<string>());
        var attributes = Assert.IsType<JsonObject>(data["attributes"]);
        Assert.Equal(2, attributes.Count);
        Assert.Equal("9223372036854775808", attributes["large-count"]?["intValue"]?.GetValue<string>());
        Assert.False(attributes["cached"]?.GetValue<bool>());
    }

    /// <summary>A failed span remains an error even when the producer omits its status message.</summary>
    [Fact]
    public void ConvertToTraceEvents_ErrorWithoutMessage_ReportsFallback()
    {
        // Arrange
        using var document = JsonDocument.Parse("""
            {
              "resourceSpans": [{"scopeSpans": [{"spans": [{
                "traceId": "trace",
                "spanId": "span",
                "name": "invoke_agent",
                "status": {"code": 2}
              }]}]}]
            }
            """);

        // Act
        var events = AspireDashboardTraceClient.ConvertToTraceEvents(document.RootElement, "resp_123", "writer");

        // Assert
        var data = Assert.IsType<JsonObject>(Assert.Single(events)["data"]);
        Assert.Equal("ERROR", data["status"]?.GetValue<string>());
        Assert.Equal("Unknown error", data["error"]?.GetValue<string>());
    }

    /// <summary>
    /// Verifies that trace data without a resource-span array emits no frontend events.
    /// </summary>
    [Theory]
    [InlineData("{}")]
    [InlineData("""{"resourceSpans":null}""")]
    public void ConvertToTraceEvents_WithoutResourceSpanArray_ReturnsNoEvents(string payload)
    {
        // Arrange
        using var document = JsonDocument.Parse(payload);

        // Act
        var events = AspireDashboardTraceClient.ConvertToTraceEvents(document.RootElement, "resp_123", "writer");

        // Assert
        Assert.Empty(events);
    }

    /// <summary>
    /// Verifies that an unparseable timestamp does not discard an otherwise valid span.
    /// </summary>
    [Fact]
    public void ConvertToTraceEvents_UnparseableTimestamp_PreservesSpanWithoutDuration()
    {
        // Arrange
        using var document = JsonDocument.Parse("""
            {
              "resourceSpans": [{
                "scopeSpans": [{
                  "spans": [{
                    "traceId": "trace",
                    "spanId": "span",
                    "name": "invoke_agent",
                    "startTimeUnixNano": "not-a-timestamp",
                    "endTimeUnixNano": 1250000000
                  }]
                }]
              }]
            }
            """);

        // Act
        var events = AspireDashboardTraceClient.ConvertToTraceEvents(document.RootElement, "resp_123", "writer");

        // Assert
        var data = Assert.Single(events)["data"]!.AsObject();
        Assert.Equal("span", data["span_id"]?.GetValue<string>());
        Assert.Null(data["start_time"]);
        Assert.Equal(1.25, data["end_time"]?.GetValue<double>());
        Assert.Null(data["duration_ms"]);
    }

    [Fact]
    public async Task GetTraceEventsAsync_UsesTraceByIdEndpointAndKeepsDashboardKeyServerSideAsync()
    {
        // Arrange
        HttpRequestMessage? observedRequest = null;
        using var client = new HttpClient(new StubHttpMessageHandler(request =>
        {
            observedRequest = request;
            return new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent("""
                    {
                      "data": {
                        "resourceSpans": [{
                          "scopeSpans": [{
                            "spans": [{
                              "traceId": "00112233445566778899aabbccddeeff",
                              "spanId": "0011223344556677",
                              "name": "invoke_agent"
                            }]
                          }]
                        }]
                      },
                      "totalCount": 1,
                      "returnedCount": 1
                    }
                    """, Encoding.UTF8, "application/json")
            };
        }));

        // Act
        var events = await AspireDashboardTraceClient.GetTraceEventsAsync(
            client,
            new Uri("https://localhost:18888"),
            "dashboard-secret",
            "00112233445566778899aabbccddeeff",
            "resp_123",
            "writer-service/writer",
            CancellationToken.None);

        // Assert
        Assert.NotNull(events);
        Assert.Single(events);
        Assert.NotNull(observedRequest);
        Assert.Equal(
            "/api/telemetry/traces/00112233445566778899aabbccddeeff",
            observedRequest.RequestUri?.PathAndQuery);
        Assert.Equal("dashboard-secret", Assert.Single(observedRequest.Headers.GetValues("x-api-key")));
        Assert.DoesNotContain("dashboard-secret", observedRequest.RequestUri?.ToString(), StringComparison.Ordinal);
    }

    [Fact]
    public async Task GetTraceEventsAsync_TruncatedTraceResponse_ReturnsUnavailableAsync()
    {
        // Arrange
        using var client = new HttpClient(new StubHttpMessageHandler(_ =>
            new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent("""
                    {
                      "data": {"resourceSpans": []},
                      "totalCount": 2,
                      "returnedCount": 1
                    }
                    """, Encoding.UTF8, "application/json")
            }));

        // Act
        var events = await AspireDashboardTraceClient.GetTraceEventsAsync(
            client,
            new Uri("https://localhost:18888"),
            "dashboard-secret",
            "00112233445566778899aabbccddeeff",
            "resp_123",
            "writer-service/writer",
            CancellationToken.None);

        // Assert
        Assert.Null(events);
    }

    [Fact]
    public async Task GetTraceEventsAsync_EmptyDashboardPayload_ReturnsNoEventsAsync()
    {
        // Arrange
        HttpRequestMessage? observedRequest = null;
        using var client = new HttpClient(new StubHttpMessageHandler(request =>
        {
            observedRequest = request;
            return new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent("""{"totalCount":0,"returnedCount":0,"data":null}""", Encoding.UTF8, "application/json")
            };
        }));

        // Act
        var events = await AspireDashboardTraceClient.GetTraceEventsAsync(
            client,
            new Uri("https://localhost:18888"),
            dashboardApiKey: null,
            "trace",
            "resp_123",
            "writer",
            CancellationToken.None);

        // Assert
        Assert.NotNull(observedRequest);
        Assert.False(observedRequest.Headers.Contains("x-api-key"));
        Assert.NotNull(events);
        Assert.Empty(events);
    }

    [Fact]
    public async Task GetTraceEventsAsync_DashboardFailure_ReturnsUnavailableWithoutThrowingAsync()
    {
        // Arrange
        using var client = new HttpClient(new StubHttpMessageHandler(_ =>
            new HttpResponseMessage(HttpStatusCode.ServiceUnavailable)));

        // Act
        var events = await AspireDashboardTraceClient.GetTraceEventsAsync(
            client,
            new Uri("https://localhost:18888"),
            "dashboard-secret",
            "00112233445566778899aabbccddeeff",
            "resp_123",
            "writer-service/writer",
            CancellationToken.None);

        // Assert
        Assert.Null(events);
    }

    [Fact]
    public void SseResponseIdCapture_ConcurrentStreams_RemainIsolated()
    {
        // Arrange
        var capturedIds = new ConcurrentBag<string>();

        // Act
        Parallel.For(0, 100, index =>
        {
            var capture = new SseResponseIdCapture();
            capture.Append(Encoding.UTF8.GetBytes($"data: {{\"response\":{{\"id\":\"resp_{index}\"}}}}\n\n"));
            capturedIds.Add(capture.ResponseId!);
        });

        // Assert
        Assert.Equal(100, capturedIds.Distinct().Count());
    }

    [Fact]
    public void TryResolveDashboardConnection_AppHostUrls_UsesLoopbackEndpointAndApiKey()
    {
        // Arrange
        var configuration = new ConfigurationBuilder()
            .AddInMemoryCollection(new Dictionary<string, string?>
            {
                ["ASPNETCORE_URLS"] = "https://localhost:16500;http://localhost:16501",
                ["AppHost:DashboardApiKey"] = "dashboard-secret"
            })
            .Build();
        var aggregator = new DevUIAggregatorHostedService(
            new DevUIResource("test-devui"),
            NullLogger.Instance,
            configuration);

        // Act
        var resolved = aggregator.TryResolveDashboardConnection(out var dashboardBaseUri, out var dashboardApiKey);

        // Assert
        Assert.True(resolved);
        Assert.Equal(new Uri("https://localhost:16500"), dashboardBaseUri);
        Assert.Equal("dashboard-secret", dashboardApiKey);
    }

    [Fact]
    public void TryResolveDashboardConnection_NonLoopbackUrl_DoesNotExposeApiKey()
    {
        // Arrange
        var configuration = new ConfigurationBuilder()
            .AddInMemoryCollection(new Dictionary<string, string?>
            {
                ["ASPNETCORE_URLS"] = "https://example.com:16500",
                ["AppHost:DashboardApiKey"] = "dashboard-secret"
            })
            .Build();
        var aggregator = new DevUIAggregatorHostedService(
            new DevUIResource("test-devui"),
            NullLogger.Instance,
            configuration);

        // Act
        var resolved = aggregator.TryResolveDashboardConnection(out _, out var dashboardApiKey);

        // Assert
        Assert.False(resolved);
        Assert.Null(dashboardApiKey);
    }

    [Fact]
    public async Task Aggregator_ResponseTraceFlow_PropagatesTraceAndReturnsDashboardSpansAsync()
    {
        // Arrange
        await using var context = await TracingProxyTestContext.StartAsync();
        using var metaResponse = await context.Client.GetAsync(new Uri("/meta", UriKind.Relative));
        metaResponse.EnsureSuccessStatusCode();
        using var request = new HttpRequestMessage(HttpMethod.Post, "/v1/responses")
        {
            Content = new StringContent(
                """{"metadata":{"entity_id":"writer-service/writer"},"input":"hello","stream":true}""",
                Encoding.UTF8,
                "application/json")
        };

        // Act
        using var response = await context.Client.SendAsync(request);
        var responseBody = await response.Content.ReadAsStringAsync();
        using var tracesResponse = await context.Client.GetAsync(new Uri("/v1/responses/resp_integration/traces", UriKind.Relative));
        using var tracesDocument = JsonDocument.Parse(await tracesResponse.Content.ReadAsStreamAsync());

        // Assert
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        Assert.Contains("resp_integration", responseBody, StringComparison.Ordinal);
        Assert.NotNull(context.AgentTraceParent);
        Assert.Matches("^00-[0-9a-f]{32}-[0-9a-f]{16}-01$", context.AgentTraceParent);
        Assert.Equal("dashboard-secret", context.DashboardApiKey);
        Assert.Equal(context.AgentTraceParent![3..35], context.DashboardTraceId);
        Assert.Equal(HttpStatusCode.OK, tracesResponse.StatusCode);
        Assert.Equal(
            "response.trace.completed",
            tracesDocument.RootElement.GetProperty("data")[0].GetProperty("type").GetString());
    }

    [Fact]
    public async Task Aggregator_ResponseBeforeMeta_StillPropagatesTraceAsync()
    {
        // Arrange
        await using var context = await TracingProxyTestContext.StartAsync();
        using var request = CreateAgentRequest("resp_before_meta");

        // Act
        using var response = await context.Client.SendAsync(request);
        await response.Content.LoadIntoBufferAsync();
        using var tracesResponse = await context.Client.GetAsync(
            new Uri("/v1/responses/resp_before_meta/traces", UriKind.Relative));

        // Assert
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        Assert.Equal(HttpStatusCode.OK, tracesResponse.StatusCode);
        Assert.Equal(0, context.DashboardResourceProbeCount);
        Assert.Equal(context.AgentTraceParents["resp_before_meta"][3..35], context.DashboardTraceId);
    }

    [Fact]
    public async Task Aggregator_DashboardIndexing_ReturnsAcceptedUntilTraceIsAvailableAsync()
    {
        // Arrange
        await using var context = await TracingProxyTestContext.StartAsync();
        context.DashboardTracePending = true;
        using var request = CreateAgentRequest("resp_indexing");
        using var response = await context.Client.SendAsync(request);
        response.EnsureSuccessStatusCode();
        var traceUri = new Uri("/v1/responses/resp_indexing/traces", UriKind.Relative);

        // Act
        using var pendingResponse = await context.Client.GetAsync(traceUri);
        context.DashboardTracePending = false;
        using var readyResponse = await context.Client.GetAsync(traceUri);

        // Assert
        Assert.Equal(HttpStatusCode.Accepted, pendingResponse.StatusCode);
        using var pending = JsonDocument.Parse(await pendingResponse.Content.ReadAsStreamAsync());
        Assert.Empty(pending.RootElement.GetProperty("data").EnumerateArray());
        Assert.Equal(HttpStatusCode.OK, readyResponse.StatusCode);
        using var ready = JsonDocument.Parse(await readyResponse.Content.ReadAsStreamAsync());
        var traceEvent = Assert.Single(ready.RootElement.GetProperty("data").EnumerateArray());
        Assert.Equal("resp_indexing", traceEvent.GetProperty("data").GetProperty("response_id").GetString());
        string traceId = context.AgentTraceParents["resp_indexing"][3..35];
        Assert.Collection(context.DashboardTraceIds,
            actual => Assert.Equal(traceId, actual),
            actual => Assert.Equal(traceId, actual));
    }

    [Fact]
    public async Task Aggregator_MetaProbeSuccess_IsLatchedAsync()
    {
        // Arrange
        await using var context = await TracingProxyTestContext.StartAsync();

        // Act
        using var firstResponse = await context.Client.GetAsync(new Uri("/meta", UriKind.Relative));
        using var firstDocument = JsonDocument.Parse(await firstResponse.Content.ReadAsStreamAsync());
        context.FailDashboardResourceProbe();
        using var secondResponse = await context.Client.GetAsync(new Uri("/meta", UriKind.Relative));
        using var secondDocument = JsonDocument.Parse(await secondResponse.Content.ReadAsStreamAsync());

        // Assert
        Assert.True(firstDocument.RootElement.GetProperty("capabilities").GetProperty("trace_retrieval").GetBoolean());
        Assert.True(secondDocument.RootElement.GetProperty("capabilities").GetProperty("trace_retrieval").GetBoolean());
        Assert.Equal(1, context.DashboardResourceProbeCount);
    }

    [Fact]
    public async Task Aggregator_NonStreamingResponse_CapturesResponseIdAndReturnsTracesAsync()
    {
        // Arrange
        await using var context = await TracingProxyTestContext.StartAsync();
        using var metaResponse = await context.Client.GetAsync(new Uri("/meta", UriKind.Relative));
        metaResponse.EnsureSuccessStatusCode();
        using var request = CreateAgentRequest("resp_non_streaming", streaming: false);

        // Act
        using var response = await context.Client.SendAsync(request);
        using var responseDocument = JsonDocument.Parse(await response.Content.ReadAsStreamAsync());
        using var tracesResponse = await context.Client.GetAsync(
            new Uri("/v1/responses/resp_non_streaming/traces", UriKind.Relative));

        // Assert
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        Assert.Equal("resp_non_streaming", responseDocument.RootElement.GetProperty("id").GetString());
        Assert.Equal(HttpStatusCode.OK, tracesResponse.StatusCode);
        Assert.Equal(context.AgentTraceParents["resp_non_streaming"][3..35], context.DashboardTraceId);
    }

    [Theory]
    [InlineData(true, "gzip")]
    [InlineData(true, "br")]
    [InlineData(false, "gzip")]
    [InlineData(false, "br")]
    public async Task Aggregator_ResponseCapture_RequestsIdentityEncodingAsync(
        bool streaming,
        string acceptedEncoding)
    {
        // Arrange
        await using var context = await TracingProxyTestContext.StartAsync(
            responseCompressionEncoding: acceptedEncoding);
        var responseId = $"resp_{(streaming ? "streaming" : "non_streaming")}_{acceptedEncoding}";
        using var request = CreateAgentRequest(responseId, streaming);
        request.Headers.AcceptEncoding.ParseAdd(acceptedEncoding);

        // Act
        using var response = await context.Client.SendAsync(request);
        var responseBody = await response.Content.ReadAsStringAsync();
        using var tracesResponse = await context.Client.GetAsync(
            new Uri($"/v1/responses/{responseId}/traces", UriKind.Relative));

        // Assert
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        Assert.Contains(responseId, responseBody, StringComparison.Ordinal);
        Assert.Empty(response.Content.Headers.ContentEncoding);
        Assert.Equal("identity", context.AgentAcceptEncoding);
        Assert.Equal(HttpStatusCode.OK, tracesResponse.StatusCode);
    }

    [Fact]
    public async Task Aggregator_LargeNonStreamingResponse_ForwardsBeforeCompletionAndThenRegistersTraceAsync()
    {
        // Arrange
        await using var context = await TracingProxyTestContext.StartAsync(pauseNonStreamingResponseAfterId: true);
        using var cancellation = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        using var request = CreateAgentRequest("resp_large", streaming: false);

        // Act: the backend waits for the test before sending the large output field.
        using var response = await context.Client.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, cancellation.Token);
        using var responseStream = await response.Content.ReadAsStreamAsync(cancellation.Token);
        using var reader = new StreamReader(responseStream);
        var prefix = await reader.ReadLineAsync(cancellation.Token);
        using var pendingTraces = await context.Client.GetAsync(new Uri("/v1/responses/resp_large/traces", UriKind.Relative));
        context.ReleaseNonStreamingResponse();
        var remainder = await reader.ReadToEndAsync(cancellation.Token);
        using var completedTraces = await context.Client.GetAsync(new Uri("/v1/responses/resp_large/traces", UriKind.Relative));

        // Assert
        Assert.Equal("{\"id\":\"resp_large\",", prefix);
        Assert.Equal($"\"output\":\"{new string('x', 2 * 1024 * 1024)}\"}}", remainder);
        Assert.Equal(HttpStatusCode.NotFound, pendingTraces.StatusCode);
        Assert.Equal(HttpStatusCode.OK, completedTraces.StatusCode);
        Assert.Equal(context.AgentTraceParents["resp_large"][3..35], context.DashboardTraceId);
    }

    [Fact]
    public async Task Aggregator_CancelledNonStreamingResponse_DoesNotRegisterTraceMappingAsync()
    {
        // Arrange
        await using var context = await TracingProxyTestContext.StartAsync(pauseNonStreamingResponseAfterId: true);
        using var cancellation = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        using var request = CreateAgentRequest("resp_cancelled_json", streaming: false);
        using var response = await context.Client.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, cancellation.Token);
        using var responseStream = await response.Content.ReadAsStreamAsync(cancellation.Token);
        using var reader = new StreamReader(responseStream);
        Assert.Contains("resp_cancelled_json", await reader.ReadLineAsync(cancellation.Token), StringComparison.Ordinal);

        // Act
        cancellation.Cancel();
        response.Dispose();
        await context.WaitForNonStreamingRequestCancellationAsync();
        using var tracesResponse = await context.Client.GetAsync(new Uri("/v1/responses/resp_cancelled_json/traces", UriKind.Relative));

        // Assert
        Assert.Equal(HttpStatusCode.NotFound, tracesResponse.StatusCode);
        Assert.Null(context.DashboardTraceId);
    }

    [Fact]
    public async Task Aggregator_DashboardTraceTimeout_ReturnsServiceUnavailableAsync()
    {
        // Arrange
        await using var context = await TracingProxyTestContext.StartAsync(dashboardTraceTimeout: true);
        using var metaResponse = await context.Client.GetAsync(new Uri("/meta", UriKind.Relative));
        metaResponse.EnsureSuccessStatusCode();
        using var request = CreateAgentRequest("resp_dashboard_timeout");
        using var response = await context.Client.SendAsync(request);
        await response.Content.LoadIntoBufferAsync();

        // Act
        using var tracesResponse = await context.Client.GetAsync(
            new Uri("/v1/responses/resp_dashboard_timeout/traces", UriKind.Relative));

        // Assert
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        Assert.Equal(HttpStatusCode.ServiceUnavailable, tracesResponse.StatusCode);
    }

    [Fact]
    public async Task Aggregator_DashboardUnavailable_DoesNotBreakAgentResponseAsync()
    {
        // Arrange
        await using var context = await TracingProxyTestContext.StartAsync(dashboardUnavailable: true);
        using var metaResponse = await context.Client.GetAsync(new Uri("/meta", UriKind.Relative));
        metaResponse.EnsureSuccessStatusCode();
        using var request = CreateAgentRequest("resp_dashboard_down");

        // Act
        using var response = await context.Client.SendAsync(request);
        var responseBody = await response.Content.ReadAsStringAsync();
        using var tracesResponse = await context.Client.GetAsync(
            new Uri("/v1/responses/resp_dashboard_down/traces", UriKind.Relative));

        // Assert
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        Assert.Contains("resp_dashboard_down", responseBody, StringComparison.Ordinal);
        Assert.Equal(HttpStatusCode.ServiceUnavailable, tracesResponse.StatusCode);
    }

    [Fact]
    public async Task Aggregator_CancelledStreamingResponse_DoesNotRegisterTraceMappingAsync()
    {
        // Arrange
        await using var context = await TracingProxyTestContext.StartAsync(pauseStreamingResponseAfterCreated: true);
        using var cancellation = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        using var request = CreateAgentRequest("resp_cancelled");
        using var response = await context.Client.SendAsync(
            request,
            HttpCompletionOption.ResponseHeadersRead,
            cancellation.Token);
        using var responseStream = await response.Content.ReadAsStreamAsync(cancellation.Token);
        using var reader = new StreamReader(responseStream);
        var createdEvent = await reader.ReadLineAsync(cancellation.Token);
        Assert.Contains("resp_cancelled", createdEvent, StringComparison.Ordinal);

        // Act
        cancellation.Cancel();
        response.Dispose();
        await context.WaitForStreamingRequestCancellationAsync();
        using var tracesResponse = await context.Client.GetAsync(
            new Uri("/v1/responses/resp_cancelled/traces", UriKind.Relative));

        // Assert
        Assert.Equal(HttpStatusCode.NotFound, tracesResponse.StatusCode);
        Assert.Null(context.DashboardTraceId);
    }

    [Fact]
    public async Task Aggregator_ConcurrentResponses_DoNotCrossWireTraceIdsAsync()
    {
        // Arrange
        await using var context = await TracingProxyTestContext.StartAsync();
        using var metaResponse = await context.Client.GetAsync(new Uri("/meta", UriKind.Relative));
        metaResponse.EnsureSuccessStatusCode();
        var responseIds = Enumerable.Range(0, 12).Select(index => $"resp_concurrent_{index}").ToArray();

        // Act
        await Task.WhenAll(responseIds.Select(async responseId =>
        {
            using var request = CreateAgentRequest(responseId);
            using var response = await context.Client.SendAsync(request);
            response.EnsureSuccessStatusCode();
            await response.Content.LoadIntoBufferAsync();
        }));

        var traceIds = new ConcurrentDictionary<string, string>();
        await Task.WhenAll(responseIds.Select(async responseId =>
        {
            using var response = await context.Client.GetAsync(
                new Uri($"/v1/responses/{responseId}/traces", UriKind.Relative));
            response.EnsureSuccessStatusCode();
            using var document = JsonDocument.Parse(await response.Content.ReadAsStreamAsync());
            var data = document.RootElement.GetProperty("data")[0].GetProperty("data");
            Assert.Equal(responseId, data.GetProperty("response_id").GetString());
            traceIds[responseId] = data.GetProperty("trace_id").GetString()!;
        }));

        // Assert
        Assert.Equal(responseIds.Length, traceIds.Values.Distinct().Count());
        foreach (var responseId in responseIds)
        {
            Assert.Equal(context.AgentTraceParents[responseId][3..35], traceIds[responseId]);
        }
    }

    /// <summary>Creating new responses beyond capacity evicts older trace mappings without losing recent traces.</summary>
    [Fact]
    public async Task Aggregator_TraceMappingCapacity_EvictsOlderResponsesAsync()
    {
        // Arrange
        await using var context = await TracingProxyTestContext.StartAsync();
        const string OldestTracePath = "/v1/responses/resp_capacity_0/traces";
        using var firstRequest = CreateAgentRequest("resp_capacity_0", streaming: false);
        using var firstResponse = await context.Client.SendAsync(firstRequest);
        firstResponse.EnsureSuccessStatusCode();
        using var initialTrace = await context.Client.GetAsync(new Uri(OldestTracePath, UriKind.Relative));
        Assert.Equal(HttpStatusCode.OK, initialTrace.StatusCode);

        // Act
        for (int i = 1; i <= 512; i++)
        {
            using var request = CreateAgentRequest($"resp_capacity_{i}", streaming: false);
            using var response = await context.Client.SendAsync(request);
            response.EnsureSuccessStatusCode();
        }

        using var evictedTrace = await context.Client.GetAsync(new Uri(OldestTracePath, UriKind.Relative));
        using var retainedTrace = await context.Client.GetAsync(new Uri("/v1/responses/resp_capacity_512/traces", UriKind.Relative));

        // Assert
        Assert.Equal(HttpStatusCode.NotFound, evictedTrace.StatusCode);
        Assert.Equal(HttpStatusCode.OK, retainedTrace.StatusCode);
        Assert.Equal(context.AgentTraceParents["resp_capacity_512"][3..35], context.DashboardTraceId);
    }

    private static HttpRequestMessage CreateAgentRequest(string responseId, bool streaming = true)
        => new(HttpMethod.Post, "/v1/responses")
        {
            Content = new StringContent(
                $$"""{"metadata":{"entity_id":"writer-service/writer","test_response_id":"{{responseId}}"},"input":"hello","stream":{{(streaming ? "true" : "false")}}}""",
                Encoding.UTF8,
                "application/json")
        };

    private sealed class StubHttpMessageHandler(Func<HttpRequestMessage, HttpResponseMessage> handler) : HttpMessageHandler
    {
        protected override Task<HttpResponseMessage> SendAsync(
            HttpRequestMessage request,
            CancellationToken cancellationToken)
            => Task.FromResult(handler(request));
    }

    private sealed class TracingProxyTestContext : IAsyncDisposable
    {
        private readonly WebApplication _agentBackend;
        private readonly WebApplication _dashboard;
        private readonly DevUIAggregatorHostedService _aggregator;
        private readonly TaskCompletionSource<bool> _streamingRequestCancelled =
            new(TaskCreationOptions.RunContinuationsAsynchronously);
        private readonly TaskCompletionSource<bool> _nonStreamingResponseReleased =
            new(TaskCreationOptions.RunContinuationsAsynchronously);
        private readonly TaskCompletionSource<bool> _nonStreamingRequestCancelled =
            new(TaskCreationOptions.RunContinuationsAsynchronously);
        private int _dashboardResourceProbeCount;
        private volatile bool _failDashboardResourceProbe;
        private volatile bool _dashboardTracePending;

        private TracingProxyTestContext(
            WebApplication agentBackend,
            WebApplication dashboard,
            DevUIAggregatorHostedService aggregator,
            HttpClient client)
        {
            this._agentBackend = agentBackend;
            this._dashboard = dashboard;
            this._aggregator = aggregator;
            this.Client = client;
        }

        public HttpClient Client { get; }

        public string? AgentTraceParent { get; private set; }

        public string? AgentAcceptEncoding { get; private set; }

        public ConcurrentDictionary<string, string> AgentTraceParents { get; } = new(StringComparer.Ordinal);

        public string? DashboardApiKey { get; private set; }

        public string? DashboardTraceId { get; private set; }

        public ConcurrentQueue<string> DashboardTraceIds { get; } = new();

        public int DashboardResourceProbeCount => Volatile.Read(ref this._dashboardResourceProbeCount);

        public bool DashboardTracePending
        {
            get => this._dashboardTracePending;
            set => this._dashboardTracePending = value;
        }

        public void FailDashboardResourceProbe() => this._failDashboardResourceProbe = true;

        public Task<bool> WaitForStreamingRequestCancellationAsync()
            => this._streamingRequestCancelled.Task.WaitAsync(TimeSpan.FromSeconds(5));

        public void ReleaseNonStreamingResponse() => this._nonStreamingResponseReleased.TrySetResult(true);

        public Task<bool> WaitForNonStreamingRequestCancellationAsync()
            => this._nonStreamingRequestCancelled.Task.WaitAsync(TimeSpan.FromSeconds(5));

        public static async Task<TracingProxyTestContext> StartAsync(
            bool dashboardUnavailable = false,
            bool dashboardTraceTimeout = false,
            bool pauseStreamingResponseAfterCreated = false,
            string? responseCompressionEncoding = null,
            bool pauseNonStreamingResponseAfterId = false)
        {
            var agentBackend = CreateWebApplication();
            var dashboard = CreateWebApplication();
            TracingProxyTestContext? testContext = null;

            agentBackend.MapPost("/v1/responses", async context =>
            {
                using var requestDocument = await JsonDocument.ParseAsync(context.Request.Body, cancellationToken: context.RequestAborted);
                var responseId = requestDocument.RootElement
                    .GetProperty("metadata")
                    .TryGetProperty("test_response_id", out var configuredResponseId)
                        ? configuredResponseId.GetString()!
                        : "resp_integration";
                var traceParent = context.Request.Headers.TraceParent.FirstOrDefault();
                testContext!.AgentTraceParent = traceParent;
                testContext.AgentAcceptEncoding = context.Request.Headers.AcceptEncoding.ToString();
                testContext.AgentTraceParents[responseId] = traceParent!;

                if (requestDocument.RootElement.TryGetProperty("stream", out var stream) && !stream.GetBoolean())
                {
                    context.Response.ContentType = "application/json";
                    if (pauseNonStreamingResponseAfterId)
                    {
                        await context.Response.WriteAsync($"{{\"id\":\"{responseId}\",\n", context.RequestAborted);
                        await context.Response.Body.FlushAsync(context.RequestAborted);
                        try
                        {
                            await testContext._nonStreamingResponseReleased.Task.WaitAsync(context.RequestAborted);
                        }
                        catch (OperationCanceledException) when (context.RequestAborted.IsCancellationRequested)
                        {
                            testContext._nonStreamingRequestCancelled.TrySetResult(true);
                            throw;
                        }

                        await context.Response.WriteAsync($"\"output\":\"{new string('x', 2 * 1024 * 1024)}\"}}", context.RequestAborted);
                        return;
                    }

                    await WriteAgentResponseAsync(
                        context,
                        JsonSerializer.SerializeToUtf8Bytes(new { id = responseId, output = Array.Empty<object>() }),
                        responseCompressionEncoding);
                    return;
                }

                context.Response.ContentType = "text/event-stream";
                var createdEvent =
                    $"data: {{\"type\":\"response.created\",\"response\":{{\"id\":\"{responseId}\"}}}}\n\n";

                if (responseCompressionEncoding is not null &&
                    context.Request.Headers.AcceptEncoding.ToString().Contains(
                        responseCompressionEncoding,
                        StringComparison.OrdinalIgnoreCase))
                {
                    await WriteAgentResponseAsync(
                        context,
                        Encoding.UTF8.GetBytes(createdEvent + "data: [DONE]\n\n"),
                        responseCompressionEncoding);
                    return;
                }

                await context.Response.WriteAsync(createdEvent, context.RequestAborted);

                if (pauseStreamingResponseAfterCreated)
                {
                    await context.Response.Body.FlushAsync(context.RequestAborted);
                    try
                    {
                        await Task.Delay(Timeout.InfiniteTimeSpan, context.RequestAborted);
                    }
                    catch (OperationCanceledException) when (context.RequestAborted.IsCancellationRequested)
                    {
                        testContext._streamingRequestCancelled.TrySetResult(true);
                        throw;
                    }
                }

                await context.Response.WriteAsync("data: [DONE]\n\n", context.RequestAborted);
            });

            dashboard.MapGet("/api/telemetry/traces/{traceId}", async Task<IResult> (HttpContext context, string traceId) =>
            {
                testContext!.DashboardApiKey = context.Request.Headers["x-api-key"].FirstOrDefault();
                testContext.DashboardTraceId = traceId;
                testContext.DashboardTraceIds.Enqueue(traceId);

                if (testContext.DashboardTracePending)
                {
                    return Results.NotFound();
                }

                if (dashboardUnavailable)
                {
                    return Results.StatusCode(StatusCodes.Status503ServiceUnavailable);
                }

                if (dashboardTraceTimeout)
                {
                    await Task.Delay(Timeout.InfiniteTimeSpan, context.RequestAborted);
                    return Results.Empty;
                }

                return Results.Json(new
                {
                    data = new
                    {
                        resourceSpans = new[]
                        {
                            new
                            {
                                scopeSpans = new[]
                                {
                                    new
                                    {
                                        spans = new[]
                                        {
                                            new
                                            {
                                                traceId,
                                                spanId = "0011223344556677",
                                                name = "invoke_agent"
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    },
                    totalCount = 1,
                    returnedCount = 1
                });
            });
            dashboard.MapGet("/api/telemetry/resources", () =>
            {
                Interlocked.Increment(ref testContext!._dashboardResourceProbeCount);
                return testContext._failDashboardResourceProbe
                    ? Results.StatusCode(StatusCodes.Status503ServiceUnavailable)
                    : Results.Json(Array.Empty<object>());
            });

            await agentBackend.StartAsync();
            await dashboard.StartAsync();

            var resource = new DevUIResource("test-devui");
            resource.Annotations.Add(new AgentServiceAnnotation(CreateBackendResource("writer-service", GetBaseAddress(agentBackend))));

            var loggerFactory = LoggerFactory.Create(_ => { });
            var aggregator = new DevUIAggregatorHostedService(
                resource,
                loggerFactory.CreateLogger<DevUIAggregatorHostedService>(),
                dashboardConnectionOverride: new AspireDashboardConnection(
                    new Uri(GetBaseAddress(dashboard)),
                    "dashboard-secret"));
            await aggregator.StartAsync(CancellationToken.None);

            testContext = new TracingProxyTestContext(
                agentBackend,
                dashboard,
                aggregator,
                new HttpClient { BaseAddress = new Uri($"http://127.0.0.1:{aggregator.AllocatedPort}") });
            return testContext;
        }

        public async ValueTask DisposeAsync()
        {
            this.Client.Dispose();
            await this._aggregator.DisposeAsync();
            await this._agentBackend.StopAsync();
            await this._agentBackend.DisposeAsync();
            await this._dashboard.StopAsync();
            await this._dashboard.DisposeAsync();
        }

        private static WebApplication CreateWebApplication()
        {
            var builder = WebApplication.CreateSlimBuilder();
            builder.Logging.ClearProviders();
            var app = builder.Build();
            app.Urls.Add("http://127.0.0.1:0");
            return app;
        }

        private static async Task WriteAgentResponseAsync(
            HttpContext context,
            byte[] responseBody,
            string? compressionEncoding)
        {
            if (compressionEncoding is null ||
                !context.Request.Headers.AcceptEncoding.ToString().Contains(
                    compressionEncoding,
                    StringComparison.OrdinalIgnoreCase))
            {
                await context.Response.Body.WriteAsync(responseBody, context.RequestAborted);
                return;
            }

            context.Response.Headers.ContentEncoding = compressionEncoding;
            await using Stream compressionStream = compressionEncoding switch
            {
                "gzip" => new GZipStream(context.Response.Body, CompressionLevel.Fastest, leaveOpen: true),
                "br" => new BrotliStream(context.Response.Body, CompressionLevel.Fastest, leaveOpen: true),
                _ => throw new InvalidOperationException($"Unsupported test compression encoding '{compressionEncoding}'.")
            };
            await compressionStream.WriteAsync(responseBody, context.RequestAborted);
        }

        private static TestBackendResource CreateBackendResource(string name, string backendUrl)
        {
            var backendUri = new Uri(backendUrl);
            var resource = new TestBackendResource(name);
            var endpoint = new EndpointAnnotation(
                ProtocolType.Tcp,
                uriScheme: backendUri.Scheme,
                name: "http",
                port: backendUri.Port,
                isProxied: false)
            {
                TargetHost = backendUri.Host
            };
            endpoint.AllocatedEndpoint = new AllocatedEndpoint(endpoint, backendUri.Host, backendUri.Port);
            resource.Annotations.Add(endpoint);
            return resource;
        }

        private static string GetBaseAddress(WebApplication app)
        {
            var addresses = app.Services.GetRequiredService<IServer>()
                .Features.Get<IServerAddressesFeature>()!;
            return addresses.Addresses.Single();
        }

        private sealed class TestBackendResource(string name) : Resource(name), IResourceWithEndpoints;
    }
}
