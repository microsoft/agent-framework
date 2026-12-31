// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Monty.Internal;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging.Abstractions;
using Moq;

namespace Microsoft.Agents.AI.Monty.UnitTests;

public sealed class MontyExecuteCodeFunctionIntegrationTests
{
    [Fact]
    public async Task ExecuteCode_PrintsAndReturnsResultAsync()
    {
        // Arrange
        MontyTestRuntime.Require();
        var function = CreateFunction();
        var arguments = new AIFunctionArguments
        {
            ["code"] = "print('hello from monty')\n1 + 2",
        };

        // Act
        var result = await function.InvokeAsync(arguments, CancellationToken.None);

        // Assert
        var text = GetResultText(result);
        Assert.Contains("hello from monty", text, StringComparison.Ordinal);
        Assert.Contains("3", text, StringComparison.Ordinal);
    }

    [Fact]
    public async Task ExecuteCode_PreservesGuestValuesInTheJsonResultAsync()
    {
        // Arrange
        MontyTestRuntime.Require();
        var function = CreateFunction();
        var expected = JsonElement.Parse("""
            {
                "null": ["2026-02-01"],
                "false": ["-1 days, 61 seconds, 5 microseconds"],
                "amount": "-1208925819614629174706177",
                "path": "/data/report.json",
                "error": { "type": "ValueError", "message": "missing field" }
            }
            """);

        // Act
        var result = await RunAsync(function, """
            from datetime import date, timedelta
            from pathlib import Path
            {
                None: {date(2026, 2, 1)},
                False: frozenset([timedelta(days=-1, seconds=61, microseconds=5)]),
                "amount": -(2**80 + 1),
                "path": Path("/data/report.json"),
                "error": ValueError("missing field"),
            }
            """);

        // Assert
        var text = Assert.IsType<TextContent>(Assert.Single(result)).Text;
        Assert.StartsWith("result:\n", text, StringComparison.Ordinal);
        Assert.True(JsonElement.DeepEquals(expected, JsonElement.Parse(text["result:\n".Length..])));
    }

    [Fact]
    public async Task ExecuteCode_PreservesUnsignedToolResultsAboveInt64Async()
    {
        // Arrange
        MontyTestRuntime.Require();
        var function = CreateFunction(AIFunctionFactory.Create(
            () => new[] { (ulong)long.MaxValue + 1, ulong.MaxValue }, name: "read_ids"));

        // Act
        var result = await RunAsync(function, """
            first, last = await read_ids()
            print(first, last, last - first)
            """);

        // Assert
        Assert.Equal("9223372036854775808 18446744073709551615 9223372036854775807", GetResultText(result).Trim());
    }

    [Fact]
    public async Task ExecuteCode_PreservesSourceLinesAndBuiltinsAsync()
    {
        // Arrange
        MontyTestRuntime.Require();
        var function = new MontyExecuteCodeFunction(new()
        {
            IncludeDetailedErrors = true,
            Tools = [AIFunctionFactory.Create(() => 4, name: "sum")],
        });

        // Act
        var error = await Assert.ThrowsAsync<InvalidOperationException>(() => RunAsync(function, "x = 1\nmissing_value"));
        var result = await RunAsync(function, """
            values = await asyncio.gather(call_tool("sum"), call_tool("sum"))
            sum(values)
            """);

        // Assert
        Assert.Contains("codeact.py:2:", error.Message, StringComparison.Ordinal);
        Assert.Equal("result:\n8", GetResultText(result));
    }

    [Fact]
    public async Task ExecuteCode_InvokesHostToolsConcurrentlyAsync()
    {
        // Arrange
        MontyTestRuntime.Require();
        var bothStarted = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        int started = 0;
        var function = CreateFunction(AIFunctionFactory.Create(async (int value, CancellationToken cancellationToken) =>
        {
            if (Interlocked.Increment(ref started) == 2)
            {
                bothStarted.SetResult();
            }
            await bothStarted.Task.WaitAsync(TimeSpan.FromSeconds(5), cancellationToken);
            return 2 * value;
        }, name: "double"));
        var arguments = new AIFunctionArguments
        {
            ["code"] =
                """
                values = await asyncio.gather(double(value=21), double(value=10))
                print(values)
                values
                """,
        };

        // Act
        var result = await function.InvokeAsync(arguments, CancellationToken.None);

        // Assert
        var text = GetResultText(result);
        Assert.Contains("[42, 20]", text, StringComparison.Ordinal);
    }

    [Fact]
    public async Task ExecuteCode_ResumesGuestWhileAnotherToolIsStillWaitingAsync()
    {
        // Arrange
        MontyTestRuntime.Require();
        var signal = new TaskCompletionSource<int>(TaskCreationOptions.RunContinuationsAsynchronously);
        int calls = 0;
        var function = CreateFunction(
            AIFunctionFactory.Create(async (CancellationToken token) =>
            {
                Interlocked.Increment(ref calls);
                return await signal.Task.WaitAsync(TimeSpan.FromSeconds(5), token);
            }, name: "wait_for_signal"),
            AIFunctionFactory.Create(() => 42, name: "read_value"),
            AIFunctionFactory.Create((int value) => signal.TrySetResult(value), name: "send_signal"));

        // Act
        var result = await RunAsync(function, """
            async def notify():
                value = await read_value()
                return await send_signal(value=value)

            await asyncio.gather(wait_for_signal(), notify())
            """);

        // Assert
        Assert.Contains("[42,true]", GetResultText(result), StringComparison.Ordinal);
        Assert.Equal(1, calls);
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task ExecuteCode_OnlyInvokesAwaitedToolsAsync(bool typeCheckingDisabled)
    {
        // Arrange
        MontyTestRuntime.Require();
        int mutations = 0;
        var function = new MontyExecuteCodeFunction(new()
        {
            TypeCheckingDisabled = typeCheckingDisabled,
            Tools =
            [
                AIFunctionFactory.Create(() => Interlocked.Increment(ref mutations), name: "mutate"),
                AIFunctionFactory.Create(() => 42, name: "query"),
            ],
        });

        // Act
        var result = await function.InvokeAsync(new AIFunctionArguments
        {
            ["code"] = "unused = mutate()\nother = call_tool('mutate')\nawait query()",
        });

        // Assert
        Assert.Contains("42", GetResultText(result), StringComparison.Ordinal);
        Assert.Equal(0, mutations);
    }

    [Theory]
    [InlineData("write(2)")]
    [InlineData("write(value='wrong type')")]
    [InlineData("write(other=2)")]
    public async Task ExecuteCode_TypeChecksBeforeAnyToolRunsAsync(string invalidCall)
    {
        // Arrange
        MontyTestRuntime.Require();
        int writes = 0;
        var function = CreateFunction(AIFunctionFactory.Create((int value) => Interlocked.Add(ref writes, value), name: "write"));

        // Act
        var error = await Assert.ThrowsAsync<InvalidOperationException>(
            () => RunAsync(function, $"await write(value=1)\nawait {invalidCall}"));

        // Assert
        Assert.Contains("type checking failed", error.Message, StringComparison.Ordinal);
        Assert.Equal(0, writes);
    }

    [Fact]
    public async Task ExecuteCode_FallbackNameDoesNotConsumeKeywordNamedNameAsync()
    {
        // Arrange
        MontyTestRuntime.Require();
        var function = CreateFunction(AIFunctionFactory.Create((string name) => name.ToUpperInvariant(), name: "upper-case"));

        // Act
        var result = await RunAsync(function, "await call_tool('upper-case', name='contoso')");

        // Assert
        Assert.Contains("CONTOSO", GetResultText(result), StringComparison.Ordinal);
    }

    [Fact]
    public async Task ExecuteCode_ValidatesCallShapeWithoutTypeCheckingAsync()
    {
        // Arrange
        MontyTestRuntime.Require();
        int calls = 0;
        var function = new MontyExecuteCodeFunction(new()
        {
            TypeCheckingDisabled = true,
            Tools = [AIFunctionFactory.Create(() => Interlocked.Increment(ref calls), name: "record")],
        });

        // Act
        var result = await RunAsync(function, """
            for coro in [record(1), call_tool(), call_tool(1), call_tool(""), call_tool("unknown")]:
                try:
                    await coro
                except Exception as exc:
                    print(type(exc).__name__)
            """);

        // Assert
        Assert.Equal("TypeError\nValueError\nValueError\nValueError\nValueError", GetResultText(result).Trim());
        Assert.Equal(0, calls);
    }

    [Fact]
    public async Task ExecuteCode_RejectsExcessPendingToolsBeforeDispatchAsync()
    {
        // Arrange
        MontyTestRuntime.Require();
        int calls = 0;
        var function = new MontyExecuteCodeFunction(new()
        {
            MaxConcurrentToolCalls = 1,
            Tools = [AIFunctionFactory.Create(() => Interlocked.Increment(ref calls), name: "record")],
        });

        // Act
        var error = await Assert.ThrowsAsync<InvalidOperationException>(
            () => RunAsync(function, "await asyncio.gather(record(), record())"));

        // Assert
        Assert.Contains("MaxConcurrentToolCalls", error.Message, StringComparison.Ordinal);
        Assert.Equal(0, calls);
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task ExecuteCode_CancellationDoesNotWaitForAnUncooperativeToolAsync(bool callerCancels)
    {
        // Arrange
        MontyTestRuntime.Require();
        var started = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource<int>(TaskCreationOptions.RunContinuationsAsynchronously);
        using var cancellation = new CancellationTokenSource();
        var function = new MontyExecuteCodeFunction(new()
        {
            RequestTimeout = TimeSpan.FromSeconds(callerCancels ? 30 : 2),
            Tools = [AIFunctionFactory.Create(() =>
            {
                started.SetResult();
                return release.Task;
            }, name: "wait_for_release")],
        });

        // Act
        var run = RunAsync(function, "await wait_for_release()", cancellation.Token);
        try
        {
            await started.Task.WaitAsync(TimeSpan.FromSeconds(5));
            if (callerCancels)
            {
                await cancellation.CancelAsync();
            }

            // Assert
            var error = await Record.ExceptionAsync(() => run.WaitAsync(TimeSpan.FromSeconds(5)));
            if (callerCancels)
            {
                Assert.IsAssignableFrom<OperationCanceledException>(error);
            }
            else
            {
                Assert.Contains("parent timeout", Assert.IsType<TimeoutException>(error).Message, StringComparison.Ordinal);
            }
        }
        finally
        {
            release.SetResult(1);
        }
    }

    [Fact]
    public async Task ExecuteCode_DeadlineDoesNotWaitForBlockingToolCancellationAsync()
    {
        // Arrange
        MontyTestRuntime.Require();
        using var release = new ManualResetEventSlim();
        var started = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var stopped = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var function = new MontyExecuteCodeFunction(new()
        {
            RequestTimeout = TimeSpan.FromSeconds(2),
            Tools = [AIFunctionFactory.Create(async (CancellationToken token) =>
            {
                using var registration = token.Register(() =>
                {
                    started.SetResult();
                    release.Wait(TimeSpan.FromSeconds(15));
                    stopped.SetResult();
                    throw new InvalidOperationException("tool cleanup failed");
                });
                await stopped.Task;
            }, name: "block")],
        });

        // Act
        var run = RunAsync(function, "await block()");
        try
        {
            await started.Task.WaitAsync(TimeSpan.FromSeconds(8));
            var error = await Assert.ThrowsAsync<TimeoutException>(() => run.WaitAsync(TimeSpan.FromSeconds(3)));

            // Assert
            Assert.Contains("parent timeout", error.Message, StringComparison.Ordinal);
            Assert.False(stopped.Task.IsCompleted);
        }
        finally
        {
            release.Set();
            await stopped.Task.WaitAsync(TimeSpan.FromSeconds(5));
        }
    }

    [Fact]
    public async Task ExecuteCode_CancelsAnOutstandingSiblingAfterGuestFailureAsync()
    {
        // Arrange
        MontyTestRuntime.Require();
        var started = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var stopped = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var function = CreateFunction(
            AIFunctionFactory.Create(async (CancellationToken token) =>
            {
                started.SetResult();
                try
                {
                    await Task.Delay(Timeout.InfiniteTimeSpan, token);
                }
                finally
                {
                    stopped.SetResult();
                }
            }, name: "wait_for_work"),
            AIFunctionFactory.Create(async (CancellationToken token) =>
            {
                await started.Task.WaitAsync(token);
                throw new InvalidOperationException("failed");
            }, name: "fail"));

        // Act
        var error = await Assert.ThrowsAsync<InvalidOperationException>(() =>
            RunAsync(function, "await asyncio.gather(wait_for_work(), fail())"));

        // Assert
        Assert.Contains("execution failed", error.Message, StringComparison.Ordinal);
        await stopped.Task.WaitAsync(TimeSpan.FromSeconds(5));
    }

    [Fact]
    public async Task CancellingABlockedReadStopsTheWorkerBeforeDisposalAsync()
    {
        // Arrange
        MontyTestRuntime.Require();
        await using var worker = new MontyProcess(
            MontyRuntimeResolver.ResolveMontyExecutable(null), new(), NullLogger.Instance, "subprocess");
        using var process = Process.GetProcessById(worker.Id);
        using var cancellation = new CancellationTokenSource();
        // With no configure frame the worker waits for input and never writes a response.
        var read = worker.ReadAsync(cancellation.Token);
        Assert.False(read.IsCompleted);

        // Act
        await cancellation.CancelAsync();
        var error = await Record.ExceptionAsync(() => read.WaitAsync(TimeSpan.FromSeconds(5)));

        // Assert
        Assert.True(error is OperationCanceledException or IOException);
        await process.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(5));
    }

    [Fact]
    public async Task CancellationStopsTheWorkerWhenPipeCleanupRunsFirstAsync()
    {
        // Arrange
        MontyTestRuntime.Require();
        await using var worker = new MontyProcess(
            MontyRuntimeResolver.ResolveMontyExecutable(null), new(), NullLogger.Instance, "subprocess");
        using var process = Process.GetProcessById(worker.Id);
        using var cancellation = new CancellationTokenSource();
        using var termination = new MontyProcess.TerminationRegistration(worker, cancellation.Token);
        // Callbacks run in reverse order. Model the pipe completing and disposing its scope first.
        using var pipeCleanup = cancellation.Token.Register(termination.Dispose);

        // Act
        await cancellation.CancelAsync();

        // Assert
        await process.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(5));
    }

    [Fact]
    public async Task KilledBridgeReleasesItsPrivateBackingDirectoriesAsync()
    {
        // Arrange
        MontyTestRuntime.Require(fileSystem: true);
        MontyFileMount[] mounts = [MontyFileMount.CreateMemory("/data")];
        var options = new MontyCodeActProviderOptions();
        var bridge = new MontyProcess(MontyRuntimeResolver.ResolveFileSystemBridgeExecutable(null),
            options, NullLogger.Instance, privateTemp: true);
        string directory = Assert.IsType<DirectoryInfo>(bridge.TempRoot).FullName;
        await using (bridge)
        {
            var client = new FileSystemBridgeClient(bridge, options, mounts, NullLogger.Instance, "test");
            await client.ConfigureAsync(FileSystemBridgeClient.BuildConfiguration(options, mounts), CancellationToken.None);
            Assert.Single(Directory.GetDirectories(directory));

            // Act
            using var process = Process.GetProcessById(bridge.Id);
            process.Kill();
            await process.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(5));
        }

        // Assert
        Assert.False(Directory.Exists(directory));
    }

    [Fact]
    public async Task ExecuteCode_ZeroSleepBudgetDisallowsPositiveSleepsAsync()
    {
        // Arrange
        MontyTestRuntime.Require();
        var function = new MontyExecuteCodeFunction(new()
        {
            ResourceLimits = new() { MaxTotalSleepDuration = TimeSpan.Zero },
        });

        // Act
        var result = await RunAsync(function, "await asyncio.sleep(0)\n42");
        var error = await Assert.ThrowsAsync<TimeoutException>(() => RunAsync(function, "await asyncio.sleep(0.001)"));

        // Assert
        Assert.Equal("result:\n42", GetResultText(result));
        Assert.Contains("sleep limit", error.Message, StringComparison.Ordinal);
    }

    [Fact]
    public async Task ExecuteCode_SharesOneSleepBudgetAcrossSyncAndAsyncCallsAsync()
    {
        // Arrange
        MontyTestRuntime.Require();
        var function = new MontyExecuteCodeFunction(new()
        {
            ResourceLimits = new() { MaxTotalSleepDuration = TimeSpan.FromMilliseconds(25) },
        });
        const string Sleeps = "import time\ntime.sleep(0.01)\nawait asyncio.sleep(0.01)\n";

        // Act
        var result = await RunAsync(function, Sleeps + "42");
        var error = await Assert.ThrowsAsync<TimeoutException>(() => RunAsync(function, Sleeps + "time.sleep(0.01)"));

        // Assert
        Assert.Equal("result:\n42", GetResultText(result));
        Assert.Contains("sleep limit", error.Message, StringComparison.Ordinal);
    }

    [Fact]
    public async Task ExecuteCode_TruncatesOutputWithoutLosingFinalValueAsync()
    {
        // Arrange
        MontyTestRuntime.Require();
        var function = new MontyExecuteCodeFunction(new() { MaxOutputCharacters = 3 });

        // Act
        var result = await RunAsync(function, """
            import sys
            print('first')
            print('warning', file=sys.stderr)
            print('second')
            42
            """);
        var empty = await RunAsync(function, "value = 42");

        // Assert
        Assert.Equal("fir\n[stdout truncated]\nstderr:\nwar\n[stderr truncated]\nresult:\n42", GetResultText(result));
        Assert.Equal("Code executed successfully without output.", GetResultText(empty));
    }

    [Fact]
    public async Task ExecuteCode_EnforcesParentSuspensionLimitAsync()
    {
        // Arrange
        MontyTestRuntime.Require();
        var function = new MontyExecuteCodeFunction(new MontyCodeActProviderOptions
        {
            Tools = [AIFunctionFactory.Create(DoubleAsync, name: "double")],
            ResourceLimits = new MontyResourceLimits { MaxSuspensions = 1 },
        });
        var arguments = new AIFunctionArguments
        {
            ["code"] = "await double(value=1)",
        };

        // Act
        var exception = await Assert.ThrowsAsync<InvalidOperationException>(
            async () => await function.InvokeAsync(arguments, CancellationToken.None));

        // Assert
        Assert.Contains("suspension limit", exception.Message, StringComparison.Ordinal);
    }

    [Fact]
    public async Task ExecuteCode_EnforcesFinalResultLimitAsync()
    {
        // Arrange
        MontyTestRuntime.Require();
        var function = new MontyExecuteCodeFunction(new MontyCodeActProviderOptions
        {
            MaxResultBytes = 32,
        });
        var arguments = new AIFunctionArguments
        {
            ["code"] = "'x' * 100",
        };

        // Act
        var exception = await Assert.ThrowsAsync<InvalidOperationException>(
            async () => await function.InvokeAsync(arguments, CancellationToken.None));

        // Assert
        Assert.Contains("final result", exception.Message, StringComparison.Ordinal);
    }

    [Fact]
    public async Task ExecuteCode_MemoryMountReadsWritesAndCapturesOutputAsync()
    {
        // Arrange
        MontyTestRuntime.Require(fileSystem: true);
        var function = new MontyExecuteCodeFunction(new MontyCodeActProviderOptions
        {
            FileMounts =
            [
                MontyFileMount.CreateMemory(
                    "/workspace",
                    [new MontyFile("input.txt", "hello monty"u8.ToArray(), "text/markdown")]),
            ],
        });
        var arguments = new AIFunctionArguments
        {
            ["code"] =
                """
                from pathlib import Path
                source = Path("/workspace/input.txt")
                value = source.read_text()
                source.write_text(value + "!")
                Path("/workspace/output.TXT").write_text(value.upper())
                value
                """,
        };

        // Act
        var result = await function.InvokeAsync(arguments, CancellationToken.None);

        // Assert
        var files = Contents(result).OfType<DataContent>().ToDictionary(
            file => Assert.IsType<string>(file.AdditionalProperties!["path"]), StringComparer.Ordinal);
        Assert.Equal(2, files.Count);
        Assert.Equal("text/markdown", files["/workspace/input.txt"].MediaType);
        Assert.Equal("hello monty!", Encoding.UTF8.GetString(files["/workspace/input.txt"].Data.Span));
        Assert.Equal("text/plain", files["/workspace/output.TXT"].MediaType);
        Assert.Equal("HELLO MONTY", Encoding.UTF8.GetString(files["/workspace/output.TXT"].Data.Span));
    }

    [Fact]
    public async Task ExecuteCode_MemoryMountDoesNotPersistAcrossInvocationsAsync()
    {
        // Arrange
        MontyTestRuntime.Require(fileSystem: true);
        var function = new MontyExecuteCodeFunction(new MontyCodeActProviderOptions
        {
            FileMounts = [MontyFileMount.CreateMemory("/workspace")],
        });

        // Act
        _ = await function.InvokeAsync(
            new AIFunctionArguments
            {
                ["code"] = "from pathlib import Path\nPath('/workspace/state.txt').write_text('state')",
            },
            CancellationToken.None);
        var second = await function.InvokeAsync(
            new AIFunctionArguments
            {
                ["code"] = "from pathlib import Path\nPath('/workspace/state.txt').exists()",
            },
            CancellationToken.None);

        // Assert
        Assert.Contains("false", GetResultText(second), StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public async Task ExecuteCode_NonJsonToolResultFailsClosedAsync()
    {
        // Arrange
        MontyTestRuntime.Require();
        var function = CreateFunction(
            AIFunctionFactory.Create(() => double.NaN, name: "non_json"));
        var arguments = new AIFunctionArguments
        {
            ["code"] =
                """
                try:
                    await non_json()
                except Exception as exc:
                    print(type(exc).__name__)
                "blocked"
                """,
        };

        // Act
        var result = await function.InvokeAsync(arguments, CancellationToken.None);

        // Assert
        Assert.Contains("RuntimeError", GetResultText(result), StringComparison.Ordinal);
    }

    [Fact]
    public async Task ExecuteCode_HostMountBlocksSymlinkEscapeAsync()
    {
        // Arrange
        MontyTestRuntime.RequireHostMount();

        var root = Directory.CreateTempSubdirectory("monty-mount-test-");
        var mounted = Directory.CreateDirectory(Path.Combine(root.FullName, "mounted"));
        var secretPath = Path.Combine(root.FullName, "secret.txt");
        File.WriteAllText(secretPath, "secret");
        File.CreateSymbolicLink(Path.Combine(mounted.FullName, "link.txt"), secretPath);

        try
        {
            var function = new MontyExecuteCodeFunction(new MontyCodeActProviderOptions
            {
                FileMounts = [new MontyFileMount(mounted.FullName, "/input")],
            });
            var arguments = new AIFunctionArguments
            {
                ["code"] =
                    """
                    from pathlib import Path
                    try:
                        Path("/input/link.txt").read_text()
                    except Exception as exc:
                        print(type(exc).__name__)
                    "blocked"
                    """,
            };

            // Act
            var result = await function.InvokeAsync(arguments, CancellationToken.None);

            // Assert
            var text = GetResultText(result);
            Assert.Contains("PermissionError", text, StringComparison.Ordinal);
            Assert.DoesNotContain("secret", text, StringComparison.Ordinal);
        }
        finally
        {
            root.Delete(recursive: true);
        }
    }

    [Fact]
    public async Task ExecuteCode_TypeChecksOpenAndFileNotFoundErrorAsync()
    {
        // Arrange
        MontyTestRuntime.Require(fileSystem: true);
        var function = new MontyExecuteCodeFunction(new MontyCodeActProviderOptions
        {
            FileMounts = [MontyFileMount.CreateMemory("/workspace")],
        });
        var arguments = new AIFunctionArguments
        {
            ["code"] =
                """
                try:
                    open("/workspace/missing.txt", "r").read()
                except FileNotFoundError:
                    print("missing")
                open("/workspace/output.txt", "w").write("created")
                "ok"
                """,
        };

        // Act
        var result = await function.InvokeAsync(arguments, CancellationToken.None);

        // Assert
        var text = GetResultText(result);
        Assert.Contains("missing", text, StringComparison.Ordinal);
        Assert.Contains("ok", text, StringComparison.Ordinal);
    }

    [Fact]
    public async Task ExecuteCode_InvalidAppendDoesNotEndTheSessionAsync()
    {
        // Arrange
        MontyTestRuntime.Require(fileSystem: true);
        var function = new MontyExecuteCodeFunction(new() { FileMounts = [MontyFileMount.CreateMemory("/data")] });

        // Act
        var result = await RunAsync(function, """
            try:
                open("/data/C:invalid", "a").close()
            except PermissionError:
                print("invalid path")
            open("report", "w").write("ok")
            """);

        // Assert
        Assert.Contains("invalid path", GetResultText(result), StringComparison.Ordinal);
        Assert.Equal("ok", Encoding.UTF8.GetString(Assert.Single(result.OfType<DataContent>()).Data.Span));
    }

    [Fact]
    public async Task ExecuteCode_FailedWritesDoNotAttachUnchangedFilesAsync()
    {
        // Arrange
        MontyTestRuntime.Require(fileSystem: true);
        var function = new MontyExecuteCodeFunction(new()
        {
            FileMounts = [MontyFileMount.CreateMemory("/data",
                [new MontyFile("nested/input.txt", "original"u8.ToArray())], writeBytesLimit: 2)],
        });

        // Act
        var result = await RunAsync(function, """
            from pathlib import Path
            source = Path("nested/input.txt")
            try:
                source.write_text("over budget")
            except Exception:
                print("rejected")
            assert source.read_text() == "original"
            Path("nested/out.txt").write_text("ok")
            """);

        // Assert
        Assert.Contains("rejected", GetResultText(result), StringComparison.Ordinal);
        var output = Assert.Single(result.OfType<DataContent>());
        Assert.Equal("/data/nested/out.txt", output.AdditionalProperties!["path"]);
        Assert.Equal("ok", Encoding.UTF8.GetString(output.Data.Span));
    }

    [Fact]
    public async Task ExecuteCode_CapturesOnlySurvivingChangesUnderTheEffectiveMountAsync()
    {
        // Arrange
        MontyTestRuntime.Require(fileSystem: true);
        var function = new MontyExecuteCodeFunction(new()
        {
            FileMounts =
            [
                MontyFileMount.CreateMemory("/data", [new MontyFile("seed", "abc"u8.ToArray())]),
                MontyFileMount.CreateMemory("/data/private", captureWrites: false),
            ],
        });

        // Act
        var result = await RunAsync(function, """
            from pathlib import Path
            open("seed", "a").write("d")
            Path("seed").rename("renamed.txt")
            Path("removed").write_text("gone")
            Path("removed").unlink()
            open("empty", "a").close()
            Path("private/no.txt").write_text("excluded")
            """);

        // Assert
        var files = result.OfType<DataContent>().ToDictionary(
            file => Assert.IsType<string>(file.AdditionalProperties!["path"]), StringComparer.Ordinal);
        Assert.Equal(2, files.Count);
        Assert.True(files["/data/empty"].Data.IsEmpty);
        Assert.Equal("abcd", Encoding.UTF8.GetString(files["/data/renamed.txt"].Data.Span));
    }

    [Theory]
    [InlineData(1, 16, 32)]
    [InlineData(3, 2, 32)]
    [InlineData(3, 16, 4)]
    public async Task ExecuteCode_ReportsCaptureOmissionsOnceAsync(int count, int perFile, int total)
    {
        // Arrange
        MontyTestRuntime.Require(fileSystem: true);
        var function = new MontyExecuteCodeFunction(new()
        {
            FileMounts = [MontyFileMount.CreateMemory("/data")],
            MaxCapturedFiles = count,
            MaxCapturedFileBytes = perFile,
            MaxTotalCapturedFileBytes = total,
        });

        // Act
        var result = await RunAsync(function, """
            from pathlib import Path
            Path('a').write_text("ab")
            Path('b').write_text("bcd")
            Path('c').write_text("cdef")
            """);

        // Assert
        Assert.Equal("/data/a", Assert.Single(result.OfType<DataContent>()).AdditionalProperties!["path"]);
        Assert.Single(result.OfType<TextContent>(), item => item.Text.Contains("[files omitted:", StringComparison.Ordinal));
    }

    [Fact]
    public async Task ExecuteCode_EmptyAppendsCaptureOnlyNewlyCreatedFilesAsync()
    {
        // Arrange
        MontyTestRuntime.RequireHostMount();
        var root = Directory.CreateTempSubdirectory();
        try
        {
            File.WriteAllText(Path.Combine(root.FullName, "existing"), "original");
            var function = new MontyExecuteCodeFunction(new() { WorkspaceRoot = root.FullName });

            // Act
            var result = await RunAsync(function, """
                from pathlib import Path
                open("existing", "a").write("")
                open("existing", "ab").write(b"")
                text = open("text", "a")
                binary = open("binary", "ab")
                Path("text").unlink()
                Path("binary").unlink()
                text.write("")
                binary.write(b"")
                """);

            // Assert
            var files = result.OfType<DataContent>().ToDictionary(
                file => Assert.IsType<string>(file.AdditionalProperties!["path"]), StringComparer.Ordinal);
            Assert.Equal(2, files.Count);
            Assert.True(files["/input/text"].Data.IsEmpty);
            Assert.True(files["/input/binary"].Data.IsEmpty);
        }
        finally
        {
            root.Delete(recursive: true);
        }
    }

    [Fact]
    public async Task ExecuteCode_PersistsDirectWorkspaceWritesEvenIfTheProgramFailsAsync()
    {
        // Arrange
        MontyTestRuntime.RequireHostMount();
        var root = Directory.CreateTempSubdirectory();
        try
        {
            var function = new MontyExecuteCodeFunction(new() { WorkspaceRoot = root.FullName });

            // Act
            await Assert.ThrowsAsync<InvalidOperationException>(() => RunAsync(function, """
                from pathlib import Path
                Path("report.txt").write_text("partial")
                raise RuntimeError("stop")
                """));

            // Assert
            Assert.Equal("partial", File.ReadAllText(Path.Combine(root.FullName, "report.txt")));
        }
        finally
        {
            root.Delete(recursive: true);
        }
    }

    [Fact]
    public async Task ExecuteCode_ExplicitOverlayOverridesWritableWorkspaceAsync()
    {
        // Arrange
        MontyTestRuntime.RequireHostMount();
        var root = Directory.CreateTempSubdirectory();
        try
        {
            var path = Path.Combine(root.FullName, "state.txt");
            File.WriteAllText(path, "original");
            var function = new MontyExecuteCodeFunction(new()
            {
                WorkspaceRoot = root.FullName,
                FileMounts = [new MontyFileMount(root.FullName, "/input/", MontyFileMountMode.Overlay, captureWrites: true)],
            });

            // Act
            var result = await RunAsync(function, """
                from pathlib import Path
                state = Path("state.txt")
                state.write_text(state.read_text() + " copy")
                """);

            // Assert
            var output = Assert.Single(result.OfType<DataContent>());
            Assert.Equal("original copy", Encoding.UTF8.GetString(output.Data.Span));
            Assert.Equal("original", File.ReadAllText(path));
        }
        finally
        {
            root.Delete(recursive: true);
        }
    }

    [Fact]
    public void WritableTurnExcludesSiblingsUntilTheLastDescendantLeaves()
    {
        // Arrange
        using var gate = new SemaphoreSlim(0, 1);
        using var root = new MontyExecutor.MountTurn(gate);
        using var child = Assert.IsType<MontyExecutor.MountTurn>(root.TryJoin());
        using var grandchild = Assert.IsType<MontyExecutor.MountTurn>(child.TryJoin());

        // Act
        child.Dispose();
        Assert.Throws<InvalidOperationException>(() => root.TryJoin());
        Assert.Null(child.TryJoin());
        root.Dispose();

        // Assert
        Assert.Equal(0, gate.CurrentCount);
        grandchild.Dispose();
        Assert.Equal(1, gate.CurrentCount);
        Assert.Null(root.TryJoin());
    }

    [Fact]
    public async Task ExecuteCode_WritableQueueAndExecutionShareOneDeadlineAsync()
    {
        // Arrange
        MontyTestRuntime.RequireHostMount();
        var root = Directory.CreateTempSubdirectory();
        var entered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        try
        {
            var function = new MontyExecuteCodeFunction(new()
            {
                WorkspaceRoot = root.FullName,
                RequestTimeout = TimeSpan.FromSeconds(3),
                Tools = [AIFunctionFactory.Create(() => entered.SetResult(), name: "signal")],
            });

            // Act
            var first = RunAsync(function, "await signal()\nawait asyncio.sleep(10)");
            await entered.Task.WaitAsync(TimeSpan.FromSeconds(5));
            // A fresh three-second budget after the first run exits would hit caller cancellation instead.
            using var caller = new CancellationTokenSource(TimeSpan.FromSeconds(5));
            var queued = RunAsync(function, "await asyncio.sleep(10)", caller.Token);

            // Assert
            await Assert.ThrowsAsync<TimeoutException>(() => first);
            var error = await Assert.ThrowsAsync<TimeoutException>(() => queued);
            Assert.Contains("parent timeout", error.Message, StringComparison.Ordinal);
            Assert.False(caller.IsCancellationRequested);
        }
        finally
        {
            root.Delete(recursive: true);
        }
    }

    [Fact]
    public async Task ExecuteCode_RejectsParallelNestedWritersButAllowsSequentialCallsAsync()
    {
        // Arrange
        MontyTestRuntime.RequireHostMount();
        var root = Directory.CreateTempSubdirectory();
        var entered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        try
        {
            MontyExecuteCodeFunction? function = null;
            var hold = AIFunctionFactory.Create(async (CancellationToken token) =>
            {
                entered.SetResult();
                await release.Task.WaitAsync(token);
            }, name: "hold");
            var nested = AIFunctionFactory.Create(async (CancellationToken token) =>
            {
                var first = RunAsync(function!, "open('report', 'w').write('first')\nawait hold()", token);
                await entered.Task.WaitAsync(token);
                var error = await Record.ExceptionAsync(() => RunAsync(function!, "open('report', 'w').write('other')", token));
                release.SetResult();
                var report = Assert.Single((await first).OfType<DataContent>());
                var after = await RunAsync(function!, "open('report').read()", token);
                return new[] { error?.Message, Encoding.UTF8.GetString(report.Data.Span), GetResultText(after) };
            }, name: "nested");
            function = new(new() { Tools = [hold, nested], WorkspaceRoot = root.FullName });

            // Act
            var result = await RunAsync(function, "await nested()", timeout.Token);

            // Assert
            var text = GetResultText(result);
            Assert.Contains("Concurrent nested access", text, StringComparison.Ordinal);
            Assert.Contains("first", text, StringComparison.Ordinal);
            Assert.DoesNotContain("other", text, StringComparison.Ordinal);
        }
        finally
        {
            release.TrySetResult();
            root.Delete(recursive: true);
        }
    }

    [Fact]
    public async Task ExecuteCode_WritableSnapshotsShareTurnsAndAllowReentrantToolsAsync()
    {
        // Arrange
        MontyTestRuntime.RequireHostMount();
        var root = Directory.CreateTempSubdirectory();
        var entered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        try
        {
            using var provider = new MontyCodeActProvider(new() { WorkspaceRoot = root.FullName, MaxCodeBytes = 128 });
            var agent = new Mock<AIAgent>().Object;
            async Task<AIFunction> SnapshotAsync()
            {
                var context = await provider.InvokingAsync(new(agent, session: null, new AIContext()), timeout.Token);
                return Assert.IsAssignableFrom<AIFunction>(Assert.Single(context!.Tools!));
            }

            var nested = await SnapshotAsync();
            provider.AddTools(AIFunctionFactory.Create(async (CancellationToken token) =>
            {
                _ = await RunAsync(nested, "open('file.txt', 'w').write('nested')", token);
                entered.SetResult();
                await release.Task.WaitAsync(token);
            }, name: "hold"));
            var first = await SnapshotAsync();
            var next = await SnapshotAsync();

            // Act
            var run = RunAsync(first, "await hold()", timeout.Token);
            await entered.Task.WaitAsync(timeout.Token);
            using var queued = new CancellationTokenSource();
            // Without the shared turn, the source-size check would fail before cancellation.
            var waiting = RunAsync(next, new string('x', 129), queued.Token);
            await queued.CancelAsync();
            release.SetResult();
            _ = await run;
            var after = await RunAsync(next, "open('file.txt').read()", timeout.Token);

            // Assert
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => waiting);
            Assert.Contains("nested", GetResultText(after), StringComparison.Ordinal);
            Assert.Empty(provider.GetFileMounts());
        }
        finally
        {
            release.TrySetResult();
            root.Delete(recursive: true);
        }
    }

    private static MontyExecuteCodeFunction CreateFunction(params AIFunction[] tools) =>
        new(new() { Tools = tools, RequestTimeout = TimeSpan.FromSeconds(20) });

    private static async Task<int> DoubleAsync(int value)
    {
        await Task.Delay(10);
        return value * 2;
    }

    private static async Task<IReadOnlyList<AIContent>> RunAsync(
        AIFunction function, string code, CancellationToken cancellationToken = default) =>
        Contents(await function.InvokeAsync(new AIFunctionArguments { ["code"] = code }, cancellationToken));

    private static IReadOnlyList<AIContent> Contents(object? result) =>
        Assert.IsAssignableFrom<IReadOnlyList<AIContent>>(result);

    private static string GetResultText(object? result) =>
        string.Join("\n", Contents(result).OfType<TextContent>().Select(static content => content.Text));
}
