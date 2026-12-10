// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using HyperlightSandbox.Api;
using Microsoft.Agents.AI.Hyperlight.Internal;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Hyperlight.UnitTests;

public sealed class SandboxExecutorTests
{
    [Theory]
    [InlineData(1)]
    [InlineData(250)]
    [InlineData(4_294_967_294L)]
    public void RunSnapshot_CapturesExecutionTimeout(long milliseconds)
    {
        // Arrange
        var timeout = TimeSpan.FromMilliseconds(milliseconds);
        var options = new HyperlightCodeActProviderOptions { ExecutionTimeout = timeout };

        // Act
        var snapshot = new SandboxExecutor.RunSnapshot([], [], [], options);
        options.ExecutionTimeout = TimeSpan.FromSeconds(30);

        // Assert
        Assert.Equal(timeout, snapshot.ExecutionTimeout);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ExecuteAsync_InitializationFailureObeysPolicyAndReleasesLockAsync(bool includeDetailedErrors)
    {
        // Arrange
        const string Detail = "synthetic-backend-diagnostic";
        var options = new HyperlightCodeActProviderOptions
        {
            HeapSize = Detail,
            IncludeDetailedErrors = includeDetailedErrors,
        };
        var snapshot = new SandboxExecutor.RunSnapshot([], [], [], options);
        using var executor = new SandboxExecutor();
        using var cancellation = new CancellationTokenSource(TimeSpan.FromSeconds(10));

        // Act
        var first = await executor.ExecuteAsync(snapshot, "void 0;", cancellation.Token);
        var second = await executor.ExecuteAsync(snapshot, "void 0;", cancellation.Token);

        // Assert
        foreach (var result in new[] { first, second })
        {
            using var json = JsonDocument.Parse(result);
            Assert.False(json.RootElement.GetProperty("success").GetBoolean());
            Assert.Equal(-1, json.RootElement.GetProperty("exit_code").GetInt32());
            var error = json.RootElement.GetProperty("stderr").GetString()!;
            Assert.Equal(includeDetailedErrors, error.Contains(Detail, StringComparison.Ordinal));
            Assert.Equal(includeDetailedErrors, error.Contains("   at ", StringComparison.Ordinal));
            Assert.Equal(includeDetailedErrors, error.Contains(nameof(SandboxExecutor.ExecuteAsync), StringComparison.Ordinal));
            if (!includeDetailedErrors)
            {
                Assert.Equal("Code execution failed.", error);
            }
        }
    }

    [Fact]
    public async Task ExecuteAsync_PreservesCancellationAsync()
    {
        // Arrange
        var snapshot = new SandboxExecutor.RunSnapshot([], [], [], new HyperlightCodeActProviderOptions());
        using var executor = new SandboxExecutor();
        using var cancellation = new CancellationTokenSource();
        cancellation.Cancel();

        // Act / Assert
        await Assert.ThrowsAnyAsync<OperationCanceledException>(
            () => executor.ExecuteAsync(snapshot, "void 0;", cancellation.Token));
    }

    [Fact]
    public async Task ExecuteAsync_CancellationDuringGuestExecutionReleasesLockAsync()
    {
        // Arrange
        Assert.SkipUnless(
            string.Equals(Environment.GetEnvironmentVariable("HYPERLIGHT_RUN_GUEST_TESTS"), "true", StringComparison.OrdinalIgnoreCase),
            "Requires explicit Hyperlight KVM guest-test configuration.");
        using var cancellation = new CancellationTokenSource();
        var cancelRun = AIFunctionFactory.Create(() =>
        {
            cancellation.Cancel();
            return "cancelled";
        }, name: "cancel_run");
        var snapshot = new SandboxExecutor.RunSnapshot(
            [cancelRun], [], [], new HyperlightCodeActProviderOptions { IncludeDetailedErrors = true });
        using var executor = new SandboxExecutor();
        var warmup = await executor.ExecuteAsync(snapshot, "console.log('ready');", CancellationToken.None);
        using var warmupJson = JsonDocument.Parse(warmup);
        Assert.True(
            warmupJson.RootElement.GetProperty("success").GetBoolean(),
            warmupJson.RootElement.GetProperty("stderr").GetString());

        // Act / Assert
        await Assert.ThrowsAnyAsync<OperationCanceledException>(
            () => executor.ExecuteAsync(snapshot, "call_tool('cancel_run', {});", cancellation.Token));

        using var recoveryCancellation = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        var recovered = await executor.ExecuteAsync(snapshot, "console.log('recovered');", recoveryCancellation.Token)
            .WaitAsync(TimeSpan.FromSeconds(10));
        using var recoveredJson = JsonDocument.Parse(recovered);
        Assert.True(
            recoveredJson.RootElement.GetProperty("success").GetBoolean(),
            recoveredJson.RootElement.GetProperty("stderr").GetString());
        Assert.Contains("recovered", recoveredJson.RootElement.GetProperty("stdout").GetString(), StringComparison.Ordinal);
    }

    [Fact]
    public async Task ExecuteAsync_DefaultTimeoutInterruptsGuestAndAllowsReuseAsync()
    {
        // Arrange
        Assert.SkipUnless(
            string.Equals(Environment.GetEnvironmentVariable("HYPERLIGHT_RUN_GUEST_TESTS"), "true", StringComparison.OrdinalIgnoreCase),
            "Requires explicit Hyperlight KVM guest-test configuration.");
        var snapshot = new SandboxExecutor.RunSnapshot(
            [], [], [], new HyperlightCodeActProviderOptions { IncludeDetailedErrors = true });
        using var executor = new SandboxExecutor();
        var warmup = await executor.ExecuteAsync(snapshot, "console.log('ready');", CancellationToken.None);
        using var warmupJson = JsonDocument.Parse(warmup);
        Assert.True(
            warmupJson.RootElement.GetProperty("success").GetBoolean(),
            warmupJson.RootElement.GetProperty("stderr").GetString());
        var elapsed = System.Diagnostics.Stopwatch.StartNew();

        // Act
        var result = await executor.ExecuteAsync(snapshot, """
            const end = Date.now() + 32000;
            while (Date.now() < end) {}
            console.log('finished');
            """, CancellationToken.None);

        // Assert
        using var json = JsonDocument.Parse(result);
        Assert.False(json.RootElement.GetProperty("success").GetBoolean());
        Assert.Equal("Code execution exceeded its time limit.", json.RootElement.GetProperty("stderr").GetString());
        Assert.True(elapsed.Elapsed < TimeSpan.FromSeconds(31), "The default execution timeout was not enforced.");
        using var recoveryCancellation = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        var recovered = await executor.ExecuteAsync(snapshot, "console.log('recovered');", recoveryCancellation.Token)
            .WaitAsync(TimeSpan.FromSeconds(10));
        using var recoveredJson = JsonDocument.Parse(recovered);
        Assert.True(
            recoveredJson.RootElement.GetProperty("success").GetBoolean(),
            recoveredJson.RootElement.GetProperty("stderr").GetString());
        Assert.Contains("recovered", recoveredJson.RootElement.GetProperty("stdout").GetString(), StringComparison.Ordinal);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ExecuteAsync_ConfiguredTimeoutUsesSnapshotAndAllowsReuseAsync(bool useWasm)
    {
        // Arrange
        Assert.SkipUnless(
            string.Equals(Environment.GetEnvironmentVariable("HYPERLIGHT_RUN_GUEST_TESTS"), "true", StringComparison.OrdinalIgnoreCase),
            "Requires explicit Hyperlight KVM guest-test configuration.");
        var options = useWasm
            ? HyperlightCodeActProviderOptions.CreateForWasm(
                Assert.IsType<string>(Environment.GetEnvironmentVariable("HYPERLIGHT_PYTHON_GUEST_PATH")))
            : new HyperlightCodeActProviderOptions();
        using var executor = new SandboxExecutor();
        var warmSnapshot = new SandboxExecutor.RunSnapshot([], [], [], options);
        var warmup = await executor.ExecuteAsync(warmSnapshot, useWasm ? "print('ready')" : "console.log('ready');", CancellationToken.None);
        using var warmupJson = JsonDocument.Parse(warmup);
        Assert.True(
            warmupJson.RootElement.GetProperty("success").GetBoolean(),
            warmupJson.RootElement.GetProperty("stderr").GetString());
        options.ExecutionTimeout = TimeSpan.FromSeconds(1);
        var limitedSnapshot = new SandboxExecutor.RunSnapshot([], [], [], options);
        options.ExecutionTimeout = TimeSpan.FromSeconds(30);
        var elapsed = System.Diagnostics.Stopwatch.StartNew();

        // Act
        var result = await executor.ExecuteAsync(limitedSnapshot, useWasm ? """
            import time
            end = time.monotonic() + 5
            while time.monotonic() < end:
                pass
            print('finished')
            """ : """
            const end = Date.now() + 5000;
            while (Date.now() < end) {}
            console.log('finished');
            """, CancellationToken.None);

        // Assert
        using var json = JsonDocument.Parse(result);
        Assert.False(json.RootElement.GetProperty("success").GetBoolean());
        Assert.Equal("Code execution exceeded its time limit.", json.RootElement.GetProperty("stderr").GetString());
        Assert.True(elapsed.Elapsed < TimeSpan.FromSeconds(2), "The captured execution timeout was not enforced.");
        using var recoveryCancellation = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        var recovered = await executor.ExecuteAsync(
            warmSnapshot, useWasm ? "print('recovered')" : "console.log('recovered');", recoveryCancellation.Token)
            .WaitAsync(TimeSpan.FromSeconds(10));
        using var recoveredJson = JsonDocument.Parse(recovered);
        Assert.True(
            recoveredJson.RootElement.GetProperty("success").GetBoolean(),
            recoveredJson.RootElement.GetProperty("stderr").GetString());
        Assert.Contains("recovered", recoveredJson.RootElement.GetProperty("stdout").GetString(), StringComparison.Ordinal);
    }

    [Fact]
    public void Fingerprint_DifferentToolSets_DifferentFingerprints()
    {
        // Arrange
        var t1 = AIFunctionFactory.Create(() => "a", name: "a");
        var t2 = AIFunctionFactory.Create(() => "b", name: "b");

        // Act
        var fpA = SandboxExecutor.RunSnapshot.ComputeFingerprint([t1], [], [], hostInputDirectory: null);
        var fpAB = SandboxExecutor.RunSnapshot.ComputeFingerprint([t1, t2], [], [], hostInputDirectory: null);

        // Assert
        Assert.NotEqual(fpA, fpAB);
    }

    [Fact]
    public void Fingerprint_OrderInsensitive_OnTools()
    {
        // Arrange
        var t1 = AIFunctionFactory.Create(() => "a", name: "a");
        var t2 = AIFunctionFactory.Create(() => "b", name: "b");

        // Act
        var fp1 = SandboxExecutor.RunSnapshot.ComputeFingerprint([t1, t2], [], [], hostInputDirectory: null);
        var fp2 = SandboxExecutor.RunSnapshot.ComputeFingerprint([t2, t1], [], [], hostInputDirectory: null);

        // Assert
        Assert.Equal(fp1, fp2);
    }

    [Fact]
    public void Fingerprint_StructuredToolNames_DifferentFingerprints()
    {
        // Arrange
        var joinedName = AIFunctionFactory.Create(() => "joined", name: "a|b");
        var firstTool = AIFunctionFactory.Create(() => "first", name: "a");
        var secondTool = AIFunctionFactory.Create(() => "second", name: "b");

        // Act
        var joinedFingerprint = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [joinedName], [], [], hostInputDirectory: null);
        var separateFingerprint = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [firstTool, secondTool], [], [], hostInputDirectory: null);

        // Assert
        Assert.NotEqual(joinedFingerprint, separateFingerprint);
    }

    [Fact]
    public void Fingerprint_SameNameDifferentToolRegistryVersionIds_DifferentFingerprints()
    {
        // Arrange
        var t1 = AIFunctionFactory.Create(() => "a", name: "t");
        var t2 = AIFunctionFactory.Create(() => "b", name: "t");
        var firstVersion = Guid.Parse("11111111-1111-1111-1111-111111111111");
        var secondVersion = Guid.Parse("22222222-2222-2222-2222-222222222222");

        // Act
        var fp1 = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [t1],
            [],
            [],
            hostInputDirectory: null,
            toolRegistryVersion: firstVersion);
        var fp2 = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [t2],
            [],
            [],
            hostInputDirectory: null,
            toolRegistryVersion: secondVersion);

        // Assert
        Assert.NotEqual(fp1, fp2);
    }

    [Fact]
    public void Fingerprint_DifferentMounts_DifferentFingerprints()
    {
        // Act
        var fpEmpty = SandboxExecutor.RunSnapshot.ComputeFingerprint([], [], [], hostInputDirectory: null);
        var fpMount = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [],
            [new FileMount("/host/a", "/input/a")],
            [],
            hostInputDirectory: null);

        // Assert
        Assert.NotEqual(fpEmpty, fpMount);
    }

    [Fact]
    public void Fingerprint_StructuredMountPaths_DifferentFingerprints()
    {
        // Act
        var joinedFingerprint = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [],
            [new FileMount("b|c->d", "a")],
            [],
            hostInputDirectory: null);
        var separateFingerprint = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [],
            [new FileMount("b", "a"), new FileMount("d", "c")],
            [],
            hostInputDirectory: null);

        // Assert
        Assert.NotEqual(joinedFingerprint, separateFingerprint);
    }

    [Fact]
    public void Fingerprint_DistinctMountPathComponents_DifferentFingerprints()
    {
        // Act
        var firstFingerprint = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [],
            [new FileMount("b->c", "a")],
            [],
            hostInputDirectory: null);
        var secondFingerprint = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [],
            [new FileMount("c", "a->b")],
            [],
            hostInputDirectory: null);

        // Assert
        Assert.NotEqual(firstFingerprint, secondFingerprint);
    }

    [Fact]
    public void Fingerprint_DifferentAllowedDomains_DifferentFingerprints()
    {
        // Act
        var fp1 = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [],
            [],
            [new AllowedDomain("https://a")],
            hostInputDirectory: null);
        var fp2 = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [],
            [],
            [new AllowedDomain("https://b")],
            hostInputDirectory: null);

        // Assert
        Assert.NotEqual(fp1, fp2);
    }

    [Fact]
    public void Fingerprint_DistinctDomainTargetAndMethod_DifferentFingerprints()
    {
        // Act
        var firstFingerprint = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [],
            [],
            [new AllowedDomain("https://a/b", ["GET"])],
            hostInputDirectory: null);
        var secondFingerprint = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [],
            [],
            [new AllowedDomain("https://a", ["b/GET"])],
            hostInputDirectory: null);

        // Assert
        Assert.NotEqual(firstFingerprint, secondFingerprint);
    }

    [Fact]
    public void Fingerprint_StructuredDomainMethods_DifferentFingerprints()
    {
        // Act
        var joinedFingerprint = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [],
            [],
            [new AllowedDomain("https://a", ["GET,POST"])],
            hostInputDirectory: null);
        var separateFingerprint = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [],
            [],
            [new AllowedDomain("https://a", ["GET", "POST"])],
            hostInputDirectory: null);

        // Assert
        Assert.NotEqual(joinedFingerprint, separateFingerprint);
    }

    [Fact]
    public void Fingerprint_StructuredAllowedDomains_DifferentFingerprints()
    {
        // Act
        var joinedFingerprint = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [],
            [],
            [new AllowedDomain("a", ["GET|b/POST"])],
            hostInputDirectory: null);
        var separateFingerprint = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [],
            [],
            [new AllowedDomain("a", ["GET"]), new AllowedDomain("b", ["POST"])],
            hostInputDirectory: null);

        // Assert
        Assert.NotEqual(joinedFingerprint, separateFingerprint);
    }

    [Fact]
    public void Fingerprint_OrderInsensitive_OnMultipleConfigurationsForSameDomain()
    {
        // Arrange
        const string Target = "https://example.invalid";
        var unspecified = new AllowedDomain(Target);
        var getOnly = new AllowedDomain(Target, ["GET"]);
        var getAndPost = new AllowedDomain(Target, ["GET", "POST"]);
        var postOnly = new AllowedDomain(Target, ["POST"]);

        // Act
        var firstFingerprint = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [], [], [getAndPost, unspecified, postOnly, getOnly], hostInputDirectory: null);
        var reorderedFingerprint = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [], [], [postOnly, getOnly, getAndPost, unspecified], hostInputDirectory: null);

        // Assert
        Assert.Equal(firstFingerprint, reorderedFingerprint);
    }

    [Fact]
    public void Fingerprint_OrderInsensitive_OnMountsDomainsAndMethods()
    {
        // Arrange
        var firstMount = new FileMount("/host/a", "/input/a");
        var secondMount = new FileMount("/host/b", "/input/b");
        var firstDomain = new AllowedDomain("https://a", ["POST", "GET"]);
        var secondDomain = new AllowedDomain("https://b", ["DELETE"]);

        // Act
        var firstFingerprint = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [],
            [firstMount, secondMount],
            [firstDomain, secondDomain],
            hostInputDirectory: null);
        var secondFingerprint = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [],
            [secondMount, firstMount],
            [secondDomain, new AllowedDomain("https://a", ["GET", "POST"])],
            hostInputDirectory: null);

        // Assert
        Assert.Equal(firstFingerprint, secondFingerprint);
    }

    [Fact]
    public void Fingerprint_DifferentSandboxOptions_DifferentFingerprints()
    {
        // Arrange
        var baseline = SandboxExecutor.RunSnapshot.ComputeFingerprint([], [], [], hostInputDirectory: null);

        // Act
        var differentBackend = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [], [], [], hostInputDirectory: null, backend: SandboxBackend.Wasm);
        var differentModule = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [], [], [], hostInputDirectory: null, modulePath: "/guest/module.wasm");
        var differentHeap = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [], [], [], hostInputDirectory: null, heapSize: "20Mi");
        var differentStack = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [], [], [], hostInputDirectory: null, stackSize: "10Mi");
        var detailedErrors = SandboxExecutor.RunSnapshot.ComputeFingerprint(
            [], [], [], hostInputDirectory: null, includeDetailedErrors: true);

        // Assert
        Assert.NotEqual(baseline, differentBackend);
        Assert.NotEqual(baseline, differentModule);
        Assert.NotEqual(baseline, differentHeap);
        Assert.NotEqual(baseline, differentStack);
        Assert.NotEqual(baseline, detailedErrors);
    }

    [Fact]
    public void Fingerprint_IsSha256Hex()
    {
        // Act
        var fingerprint = SandboxExecutor.RunSnapshot.ComputeFingerprint([], [], [], hostInputDirectory: null);

        // Assert
        Assert.Matches("^[0-9A-F]{64}$", fingerprint);
    }

    [Fact]
    public void RunSnapshot_CapturesMutableInputs()
    {
        // Arrange
        var tools = new List<AIFunction> { AIFunctionFactory.Create(() => "ok", name: "tool") };
        var mounts = new List<FileMount> { new("/host", "/input") };
        var methods = new List<string> { "GET" };
        var domains = new List<AllowedDomain> { new("https://example.com", methods) };
        var options = new HyperlightCodeActProviderOptions
        {
            HeapSize = "10Mi",
            StackSize = "5Mi",
            HostInputDirectory = "/host/input",
            IncludeDetailedErrors = true,
        };

        // Act
        var snapshot = new SandboxExecutor.RunSnapshot(tools, mounts, domains, options);
        tools.Clear();
        mounts.Clear();
        domains.Clear();
        methods.Add("POST");
        options.HeapSize = "20Mi";
        options.StackSize = "10Mi";
        options.HostInputDirectory = "/host/other";
        options.IncludeDetailedErrors = false;

        // Assert
        Assert.Single(snapshot.Tools);
        Assert.Single(snapshot.FileMounts);
        var domain = Assert.Single(snapshot.AllowedDomains);
        Assert.Equal(["GET"], domain.Methods);
        Assert.Equal("10Mi", snapshot.HeapSize);
        Assert.Equal("5Mi", snapshot.StackSize);
        Assert.Equal("/host/input", snapshot.HostInputDirectory);
        Assert.True(snapshot.IncludeDetailedErrors);
    }

    [Fact]
    public void Fingerprint_DifferentHostInputDirectory_DifferentFingerprints()
    {
        // Act
        var fpNone = SandboxExecutor.RunSnapshot.ComputeFingerprint([], [], [], hostInputDirectory: null);
        var fpDir = SandboxExecutor.RunSnapshot.ComputeFingerprint([], [], [], hostInputDirectory: "/tmp/work");

        // Assert
        Assert.NotEqual(fpNone, fpDir);
    }
}
