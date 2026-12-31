// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.Linq;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Monty.Internal;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;
using Monty.V1;
using Moq;
using Exception = System.Exception;

namespace Microsoft.Agents.AI.Monty.UnitTests;

public sealed class MontyLoggingTests
{
    [Fact]
    public async Task HostCall_ExpiredDeadlineDoesNotDispatchWithLiveToolTokenAsync()
    {
        // Arrange
        using var provider = new CapturingLoggerProvider();
        var tool = new ResultTool(42);
        var calls = new MontyHostCalls(new(), [tool], approvalRequired: false, provider.CreateLogger("test"), "execution");
        calls.Register(new FunctionCall { CallId = 1, FunctionName = tool.Name, Values = new Arena() });
        var futures = new ResolveFutures { PendingCallIds = { 1 } };

        // Act
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() =>
            calls.ResolveAsync(futures, CancellationToken.None, new CancellationToken(canceled: true)));

        // Assert
        Assert.Equal(0, calls.Invoked);
        Assert.Empty(provider.Records);
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task HostResult_OnlyAcceptsValuesWithinExactUtf8BudgetAsync(bool rawJson)
    {
        // Arrange
        using var provider = new CapturingLoggerProvider();
        object value = rawJson ? JsonElement.Parse("\"é\"") : new[] { new string('a', 200), new string('b', 6_000) };
        int exactBytes = rawJson ? 4 : JsonSerializer.SerializeToUtf8Bytes(value, AIJsonUtilities.DefaultOptions).Length;
        var tool = new ResultTool(value);

        // Act
        var response = await ResolveAsync(provider, tool, exactBytes);
        var error = await Assert.ThrowsAsync<InvalidOperationException>(() => ResolveAsync(provider, tool, exactBytes - 1));

        // Assert
        Assert.Null(Assert.Single(response.ResumeFutures.Results).Result.Error);
        Assert.Contains("MaxToolResultBytes", error.Message, StringComparison.Ordinal);
        Assert.Single(provider.Records, record => record.EventId.Id == 1004);
        Assert.Single(provider.Records, record => record.EventId.Id == 1007);
        Assert.DoesNotContain(provider.Records, record => record.EventId.Id == 1011);
    }

    [Theory]
    [InlineData(4, 10_000)]
    [InlineData(8_192, 3)]
    public async Task HostResult_StopsNativeSerializationBeforeEnumeratingTheEntireResultAsync(int tokenLength, int count)
    {
        // Arrange
        using var provider = new CapturingLoggerProvider();
        int visited = 0;
        string token = new('x', tokenLength);
        var tool = new ResultTool(Enumerable.Range(0, count).Select(_ =>
        {
            visited++;
            return token;
        }));

        // Act
        var error = await Assert.ThrowsAsync<InvalidOperationException>(() => ResolveAsync(provider, tool, 32));

        // Assert
        Assert.Contains("MaxToolResultBytes", error.Message, StringComparison.Ordinal);
        Assert.InRange(visited, 1, count - 1);
        Assert.Single(provider.Records, record => record.EventId.Id == 1007);
    }

    [Theory]
    [InlineData("depth")]
    [InlineData("nodes")]
    [InlineData("numeric")]
    [InlineData("serialization")]
    public async Task HostResult_InvalidConversionFailsExecutionAndLogsOnceAsync(string scenario)
    {
        // Arrange
        using var provider = new CapturingLoggerProvider();
        object value = scenario switch
        {
            "depth" => JsonElement.Parse(new string('[', 64) + "0" + new string(']', 64)),
            "nodes" => new int[MontyProtocolValidator.MaxArenaNodes],
            "numeric" => JsonElement.Parse("1e999"),
            _ => new FaultingResult(),
        };

        // Act
        var error = await Assert.ThrowsAsync<InvalidOperationException>(() => ResolveAsync(provider, new ResultTool(value), 256_000));

        // Assert
        Assert.DoesNotContain("private", error.ToString(), StringComparison.Ordinal);
        var failure = Assert.Single(provider.Records, record => record.EventId.Id == 1011);
        Assert.Null(failure.Exception);
        Assert.DoesNotContain("private", failure.Message, StringComparison.Ordinal);
        Assert.DoesNotContain(provider.Records, record => record.EventId.Id is 1004 or 1007);
    }

    [Theory]
    [InlineData(1)]
    [InlineData(26)]
    public async Task HostException_RemainsCatchableAndRedactedWithTinyResultBudgetAsync(int maxBytes)
    {
        // Arrange
        using var provider = new CapturingLoggerProvider();
        var tool = AIFunctionFactory.Create(() => Task.FromException<int>(new InvalidOperationException("private")), name: "fail");

        // Act
        var response = await ResolveAsync(provider, tool, maxBytes, detailed: true);

        // Assert
        var error = Assert.Single(response.ResumeFutures.Results).Result.Error;
        Assert.Equal("RuntimeError", error.ExcType);
        Assert.InRange(Encoding.UTF8.GetByteCount(error.Message), 0, maxBytes);
        Assert.DoesNotContain("private", error.Message, StringComparison.Ordinal);
        Assert.Single(provider.Records, record => record.EventId.Id == 1011);
        Assert.DoesNotContain(provider.Records, record => record.EventId.Id is 1004 or 1007);
    }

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
        using var codeAct = new MontyCodeActProvider(loggerFactory: loggerFactory);
        var context = await codeAct.InvokingAsync(new(Mock.Of<AIAgent>(), session: null, new AIContext()));
        var function = Assert.IsAssignableFrom<AIFunction>(Assert.Single(context!.Tools!));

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
            Tools = [AIFunctionFactory.Create((string input) => Task.FromException<int>(
                new InvalidOperationException("private diagnostic: " + input)), name: "fail")],
        }, loggerFactory: loggerFactory);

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

    private static Task<ClientRequest> ResolveAsync(CapturingLoggerProvider provider, AIFunction tool, int maxBytes, bool detailed = false)
    {
        var options = new MontyCodeActProviderOptions { MaxToolResultBytes = maxBytes, IncludeDetailedErrors = detailed };
        var calls = new MontyHostCalls(options, [tool], approvalRequired: false, provider.CreateLogger("test"), "execution");
        calls.Register(new FunctionCall { CallId = 1, FunctionName = tool.Name, Values = new Arena() });
        return calls.ResolveAsync(new ResolveFutures { PendingCallIds = { 1 } }, CancellationToken.None, CancellationToken.None);
    }

    private sealed class ResultTool(object value) : AIFunction
    {
        public override string Name => "get_result";

        protected override ValueTask<object?> InvokeCoreAsync(AIFunctionArguments arguments, CancellationToken cancellationToken) =>
            new(value);
    }

    private sealed class FaultingResult
    {
        public string Value => throw new InvalidOperationException("private serialization detail");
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
