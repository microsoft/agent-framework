// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Monty.Internal;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;

namespace Microsoft.Agents.AI.Monty.UnitTests;

public sealed class MontyLoggingTests
{
    [Fact]
    public async Task ExecuteCode_EmitsLifecycleLogsWithoutPayloadsAsync()
    {
        // Arrange
        MontyTestRuntime.Require();
        using var provider = new CapturingLoggerProvider();
        using var loggerFactory = LoggerFactory.Create(logging =>
        {
            logging.SetMinimumLevel(LogLevel.Trace);
            logging.AddProvider(provider);
        });
        var function = new MontyExecuteCodeFunction(new MontyCodeActProviderOptions
        {
            LoggerFactory = loggerFactory,
        });

        // Act
        _ = await function.InvokeAsync(
            new AIFunctionArguments { ["code"] = "print('sensitive payload')\n42" },
            CancellationToken.None);

        // Assert
        Assert.Contains(provider.Records, record => record.EventId.Id == 1000);
        Assert.Contains(provider.Records, record => record.EventId.Id == 1001);
        Assert.Contains(provider.Records, record => record.EventId.Id == 1006);
        Assert.DoesNotContain(
            provider.Records,
            record => record.Message.Contains("sensitive payload", StringComparison.Ordinal));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ExecuteCode_DetailedErrorsAreOptInAndNeverLoggedAsync(bool detailed)
    {
        // Arrange
        MontyTestRuntime.Require();
        using var provider = new CapturingLoggerProvider();
        using var loggerFactory = LoggerFactory.Create(logging => logging.SetMinimumLevel(LogLevel.Trace).AddProvider(provider));
        var function = new MontyExecuteCodeFunction(new()
        {
            IncludeDetailedErrors = detailed,
            LoggerFactory = loggerFactory,
            Tools = [AIFunctionFactory.Create((string input) => Task.FromException<int>(
                new InvalidOperationException("private diagnostic: " + input)), name: "fail")],
        });

        // Act
        var result = await function.InvokeAsync(new AIFunctionArguments
        {
            ["code"] = "try:\n    await fail(input='private argument')\nexcept RuntimeError as exc:\n    print(str(exc))",
        });
        var error = await Assert.ThrowsAsync<InvalidOperationException>(async () =>
            await function.InvokeAsync(new AIFunctionArguments { ["code"] = "raise ValueError('private guest error')" }));

        // Assert
        var printed = Assert.Single(Assert.IsAssignableFrom<IEnumerable<AIContent>>(result).OfType<TextContent>()).Text.Trim();
        if (detailed)
        {
            Assert.Contains("private diagnostic: private argument", printed, StringComparison.Ordinal);
            Assert.Contains("private guest error", error.Message, StringComparison.Ordinal);
        }
        else
        {
            Assert.Equal("Host tool execution failed.", printed);
            Assert.DoesNotContain("private", error.ToString(), StringComparison.Ordinal);
        }
        Assert.Contains(provider.Records, record => record.EventId.Id == 1011);
        Assert.Contains(provider.Records, record => record.EventId.Id == 1008);
        Assert.All(provider.Records, record =>
        {
            Assert.Null(record.Exception);
            Assert.DoesNotContain("private", record.Message, StringComparison.Ordinal);
        });
    }

    [Fact]
    public async Task ExecuteCode_TracesBinaryIdentitiesButNotPayloadsOrErrorDetailsAsync()
    {
        // Arrange
        MontyTestRuntime.Require(fileSystem: true);
        using var parent = new Activity("test").SetIdFormat(ActivityIdFormat.W3C).Start();
        var stopped = new ConcurrentQueue<Activity>();
        using var listener = new ActivityListener
        {
            ShouldListenTo = source => string.Equals(source.Name, "Microsoft.Agents.AI.Monty", StringComparison.Ordinal),
            Sample = (ref ActivityCreationOptions<ActivityContext> _) => ActivitySamplingResult.AllData,
            ActivityStopped = stopped.Enqueue,
        };
        ActivitySource.AddActivityListener(listener);
        var function = new MontyExecuteCodeFunction(new()
        {
            IncludeDetailedErrors = true,
            FileMounts = [MontyFileMount.CreateMemory("/private-data")],
            Tools = [AIFunctionFactory.Create((string input) => Task.FromException<int>(
                new InvalidOperationException("private diagnostic: " + input)), name: "fail")],
        });

        // Act
        await Assert.ThrowsAsync<InvalidOperationException>(async () =>
            await function.InvokeAsync(new AIFunctionArguments { ["code"] = "print('private output')\nawait fail(input='private argument')" }));

        // Assert
        var execution = Assert.Single(stopped, span => span.ParentSpanId == parent.SpanId);
        var tool = Assert.Single(stopped, span => span.ParentSpanId == execution.SpanId);
        Assert.Equal("fail", tool.GetTagItem("gen_ai.tool.name"));
        Assert.Matches("^[0-9A-F]{64}$", Assert.IsType<string>(execution.GetTagItem("monty.worker.sha256")));
        Assert.Matches("^[0-9A-F]{64}$", Assert.IsType<string>(execution.GetTagItem("monty.fs_bridge.sha256")));
        foreach (var span in new[] { execution, tool })
        {
            Assert.Equal(ActivityStatusCode.Error, span.Status);
            var tags = span.TagObjects.Concat(span.Events.SelectMany(e => e.Tags));
            var recorded = span.StatusDescription + string.Join(" ", tags);
            Assert.DoesNotContain("private", recorded, StringComparison.Ordinal);
            Assert.DoesNotContain(MontyRuntimeResolver.ResolveMontyExecutable(null), recorded, StringComparison.Ordinal);
            Assert.DoesNotContain(MontyRuntimeResolver.ResolveFileSystemBridgeExecutable(null), recorded, StringComparison.Ordinal);
        }
    }

    private sealed class CapturingLoggerProvider : ILoggerProvider
    {
        public ConcurrentQueue<LogRecord> Records { get; } = new();

        public ILogger CreateLogger(string categoryName) => new CapturingLogger(this.Records);

        public void Dispose()
        {
        }

        private sealed class CapturingLogger(ConcurrentQueue<LogRecord> records) : ILogger
        {
            public IDisposable? BeginScope<TState>(TState state)
                where TState : notnull =>
                null;

            public bool IsEnabled(LogLevel logLevel) => true;

            public void Log<TState>(
                LogLevel logLevel,
                EventId eventId,
                TState state,
                Exception? exception,
                Func<TState, Exception?, string> formatter)
            {
                records.Enqueue(new LogRecord(eventId, formatter(state, exception), exception));
            }
        }
    }

    private sealed record LogRecord(EventId EventId, string Message, Exception? Exception);
}
