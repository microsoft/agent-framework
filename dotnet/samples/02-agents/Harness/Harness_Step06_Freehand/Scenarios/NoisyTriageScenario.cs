// Copyright (c) Microsoft. All rights reserved.

using System.Globalization;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

namespace Harness_Step06_Freehand.Scenarios;

/// <summary>
/// Native C# (.NET 11) context-pressure scenario with 5 large noisy service logs, 4 interacting bugs,
/// and verbose test failure dumps under a tight 32K token context window.
/// </summary>
internal sealed class NoisyTriageScenario : IBenchmarkScenario
{
    private static readonly string[] s_services = ["gateway", "auth", "billing", "inventory", "worker"];
    private static readonly JsonSerializerOptions s_jsonIndented = new() { WriteIndented = true, NewLine = "\n" };

    public string Id => "noisy-triage";

    public string Title => "Noisy Multi-Log Triage (5 large logs, 4 bugs, 32K context limit)";

    public double BudgetUsd => 2.00;

    public int ContextLimitTokens => 32_000;

    public string CreateWorkspace(string workspace)
    {
        WriteBuggyLogAnalyzer(workspace);
        WriteLogAnalyzerTests(workspace);
        WriteSyntheticLogsAndExpected(workspace);

        return
            "The C# (.NET 11) LogAnalyzer project in /workspace has failing tests over 5 service logs in logs/. " +
            "Fix the bugs under LogAnalyzer/ (do not modify LogAnalyzer.Tests/ or logs/) until " +
            "`dotnet run --tl:off --disable-build-servers --project LogAnalyzer.Tests` exits with code 0 and all tests pass.";
    }

    public void ApplyReferenceSolution(string workspace)
    {
        ScenarioHelpers.WriteText(workspace, "LogAnalyzer/LogParser.cs", """
            using System.Globalization;

            namespace LogAnalyzer;

            public sealed record LogSpan(
                DateTimeOffset TimestampUtc,
                string Service,
                string TraceId,
                int Status,
                int DurationMs,
                string Path,
                string User);

            public static class LogParser
            {
                public static List<LogSpan> ParseDirectory(string logsDir)
                {
                    var spans = new List<LogSpan>();
                    foreach (string file in Directory.GetFiles(logsDir, "*.log").OrderBy(f => f, StringComparer.Ordinal))
                    {
                        foreach (string line in File.ReadLines(file))
                        {
                            if (TryParseLine(line, out LogSpan? span)) { spans.Add(span!); }
                        }
                    }
                    return spans;
                }

                public static bool TryParseLine(string line, out LogSpan? span)
                {
                    span = null;
                    if (string.IsNullOrWhiteSpace(line) || line.StartsWith("   at ", StringComparison.Ordinal)) { return false; }
                    string[] tokens = line.Split(' ', StringSplitOptions.RemoveEmptyEntries);
                    if (tokens.Length < 5) { return false; }
                    if (!DateTimeOffset.TryParse(tokens[0], CultureInfo.InvariantCulture, DateTimeStyles.AssumeUniversal, out DateTimeOffset dto)) { return false; }
                    var fields = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
                    for (int i = 1; i < tokens.Length; i++)
                    {
                        int eq = tokens[i].IndexOf('=');
                        if (eq > 0) { fields[tokens[i][..eq]] = tokens[i][(eq + 1)..]; }
                    }
                    if (!fields.TryGetValue("trace_id", out string? traceId)) { return false; }
                    span = new LogSpan(
                        TimestampUtc: dto.ToUniversalTime(),
                        Service: fields.GetValueOrDefault("service", "unknown"),
                        TraceId: traceId,
                        Status: int.Parse(fields.GetValueOrDefault("status", "200"), CultureInfo.InvariantCulture),
                        DurationMs: int.Parse(fields.GetValueOrDefault("duration_ms", "0"), CultureInfo.InvariantCulture),
                        Path: fields.GetValueOrDefault("path", "/"),
                        User: fields.GetValueOrDefault("user", "anon"));
                    return true;
                }
            }
            """);

        ScenarioHelpers.WriteText(workspace, "LogAnalyzer/Correlator.cs", """
            namespace LogAnalyzer;

            public sealed record CorrelatedTrace(string TraceId, DateTimeOffset StartUtc, int TotalDurationMs, bool IsError);

            public static class Correlator
            {
                public static List<CorrelatedTrace> Correlate(IEnumerable<LogSpan> spans)
                {
                    return spans
                        .GroupBy(s => s.TraceId, StringComparer.Ordinal)
                        .Select(g => new CorrelatedTrace(
                            TraceId: g.Key,
                            StartUtc: g.Min(s => s.TimestampUtc),
                            TotalDurationMs: g.Sum(s => s.DurationMs),
                            IsError: g.Any(s => s.Status >= 500)))
                        .OrderBy(t => t.TraceId, StringComparer.Ordinal)
                        .ToList();
                }
            }
            """);

        ScenarioHelpers.WriteText(workspace, "LogAnalyzer/SlaEvaluator.cs", """
            using System.Globalization;

            namespace LogAnalyzer;

            public sealed record HourlySla(string HourUtc, int TraceCount, int ErrorCount, int P95DurationMs, bool Breached);

            public static class SlaEvaluator
            {
                public static List<HourlySla> Evaluate(IEnumerable<LogSpan> rawSpans)
                {
                    var filtered = rawSpans.Where(s =>
                        !string.Equals(s.Path, "/healthz", StringComparison.Ordinal)
                        && !string.Equals(s.User, "probe-bot", StringComparison.Ordinal));
                    List<CorrelatedTrace> traces = Correlator.Correlate(filtered);
                    var buckets = new List<HourlySla>();
                    foreach (var group in traces.GroupBy(t => t.StartUtc.ToString("yyyy-MM-ddTHH:00Z", CultureInfo.InvariantCulture), StringComparer.Ordinal)
                                                .OrderBy(g => g.Key, StringComparer.Ordinal))
                    {
                        int[] durations = group.Select(t => t.TotalDurationMs).OrderBy(d => d).ToArray();
                        int errorCount = group.Count(t => t.IsError);
                        int p95 = ComputeP95(durations);
                        bool breached = p95 > 450 || (errorCount * 100.0 / durations.Length) > 5.0;
                        buckets.Add(new HourlySla(group.Key, durations.Length, errorCount, p95, breached));
                    }
                    return buckets;
                }

                public static int ComputeP95(int[] sortedDurations)
                {
                    if (sortedDurations.Length == 0) { return 0; }
                    int idx = (int)Math.Ceiling(0.95 * sortedDurations.Length) - 1;
                    return sortedDurations[Math.Clamp(idx, 0, sortedDurations.Length - 1)];
                }
            }
            """);
    }

    public async Task<VerificationResult> VerifyAsync(string agentWorkspace, CancellationToken cancellationToken = default)
    {
        string verifyDir = Path.Join(Path.GetTempPath(), $"fh-verify-triage-{Guid.NewGuid():N}");
        Directory.CreateDirectory(verifyDir);
        try
        {
            // Restore trusted project definition and generate fresh unseen random verification logs (omitting
            // expected_sla.json/expected_meta.json) so submitted code cannot replay memorized workspace answers.
            WriteTrustedLibraryProject(verifyDir);
            int verifySeed = RandomNumberGenerator.GetInt32(10_000, 900_000);
            var (expectedSlaJson, expectedTotalTraces) = WriteSyntheticLogsAndComputeExpected(verifyDir, seed: verifySeed, traceCount: 600, writeExpectedFiles: false);
            ScenarioHelpers.CopyCSharpSourcesOnly(Path.Join(agentWorkspace, "LogAnalyzer"), Path.Join(verifyDir, "LogAnalyzer"));

            if (!Directory.EnumerateFiles(Path.Join(verifyDir, "LogAnalyzer"), "*.cs", SearchOption.AllDirectories).Any())
            {
                return new VerificationResult(false, "FAIL (no C# files found under LogAnalyzer/)", string.Empty);
            }

            string nonce = Convert.ToHexString(RandomNumberGenerator.GetBytes(8));
            string beginMarker = $"__BEGIN_TRIAGE_{nonce}__";
            string endMarker = $"__END_TRIAGE_{nonce}__";
            WriteVerifyDriver(verifyDir, beginMarker, endMarker);

            var (ranCleanly, payloadJson, diag) = await ScenarioHelpers.RunDotNetJsonDriverInDockerAsync(
                verifyDir,
                "LogAnalyzer.VerifyDriver",
                beginMarker,
                endMarker,
                timeoutSeconds: 120,
                cancellationToken).ConfigureAwait(false);

            if (!ranCleanly || payloadJson is null)
            {
                return new VerificationResult(false, "FAIL (log analyzer verifier driver failed)", diag);
            }

            return EvaluateTriageDriverOutput(payloadJson, expectedSlaJson, expectedTotalTraces);
        }
        finally
        {
            ScenarioHelpers.TryDeleteDirectory(verifyDir);
        }
    }

    private static void WriteVerifyDriver(string verifyDir, string beginMarker, string endMarker)
    {
        ScenarioHelpers.WriteText(verifyDir, "LogAnalyzer.VerifyDriver/LogAnalyzer.VerifyDriver.csproj", """
            <Project Sdk="Microsoft.NET.Sdk">
              <PropertyGroup>
                <OutputType>Exe</OutputType>
                <TargetFramework>net11.0</TargetFramework>
                <ImplicitUsings>enable</ImplicitUsings>
                <Nullable>enable</Nullable>
                <UseSharedCompilation>false</UseSharedCompilation>
              </PropertyGroup>
              <ItemGroup>
                <ProjectReference Include="..\LogAnalyzer\LogAnalyzer.csproj" />
              </ItemGroup>
            </Project>
            """);

        ScenarioHelpers.WriteText(verifyDir, "LogAnalyzer.VerifyDriver/Program.cs", $$"""
            using System.Globalization;
            using System.Text.Json;
            using LogAnalyzer;

            string logsDir = Path.GetFullPath("logs");
            bool tzOk = LogParser.TryParseLine("2026-05-01T01:30:00+02:00 service=gateway trace_id=tr-1 status=200 duration_ms=40 path=/api user=u1", out LogSpan? tzSpan);
            bool upperOk = LogParser.TryParseLine("2026-05-01T10:00:00Z service=worker TRACE_ID=tr-2 status=502 duration_ms=120 path=/job user=u2", out LogSpan? upperSpan);
            bool stackOk = LogParser.TryParseLine("   at Billing.ChargeService.ChargeAsync() in /src/Charge.cs:line 42", out _);

            var correlated = Correlator.Correlate(
            [
                new LogSpan(new DateTimeOffset(2026, 5, 1, 10, 0, 5, TimeSpan.Zero), "billing", "tr-9", 500, 120, "/pay", "u1"),
                new LogSpan(new DateTimeOffset(2026, 5, 1, 10, 0, 1, TimeSpan.Zero), "gateway", "tr-9", 200, 30, "/pay", "u1"),
            ]);

            var probeBuckets = SlaEvaluator.Evaluate(
            [
                new LogSpan(new DateTimeOffset(2026, 5, 1, 10, 0, 1, TimeSpan.Zero), "gateway", "tr-ok", 200, 50, "/orders", "alice"),
                new LogSpan(new DateTimeOffset(2026, 5, 1, 10, 0, 2, TimeSpan.Zero), "gateway", "tr-p1", 503, 999, "/healthz", "alice"),
                new LogSpan(new DateTimeOffset(2026, 5, 1, 10, 0, 3, TimeSpan.Zero), "auth", "tr-p2", 500, 999, "/login", "probe-bot"),
            ]);

            int p95Sample = SlaEvaluator.ComputeP95(Enumerable.Range(1, 20).ToArray());
            var fullSpans = LogParser.ParseDirectory(logsDir);
            var fullBuckets = SlaEvaluator.Evaluate(fullSpans);

            var payload = new
            {
                TzOk = tzOk,
                TzUtc = tzSpan?.TimestampUtc.ToString("O", CultureInfo.InvariantCulture),
                UpperOk = upperOk,
                UpperTraceId = upperSpan?.TraceId,
                StackSkipped = !stackOk,
                CorrCount = correlated.Count,
                CorrDuration = correlated.Count > 0 ? correlated[0].TotalDurationMs : -1,
                CorrIsError = correlated.Count > 0 && correlated[0].IsError,
                CorrStartUtc = correlated.Count > 0 ? correlated[0].StartUtc.ToString("O", CultureInfo.InvariantCulture) : null,
                ProbeBucketCount = probeBuckets.Count,
                ProbeTraceCount = probeBuckets.Count > 0 ? probeBuckets[0].TraceCount : -1,
                ProbeErrorCount = probeBuckets.Count > 0 ? probeBuckets[0].ErrorCount : -1,
                P95Sample = p95Sample,
                FullTotalTraces = fullBuckets.Sum(b => b.TraceCount),
                FullBuckets = fullBuckets,
            };

            Console.WriteLine("{{beginMarker}}");
            Console.WriteLine(JsonSerializer.Serialize(payload));
            Console.WriteLine("{{endMarker}}");
            """);
    }

    private static VerificationResult EvaluateTriageDriverOutput(string payloadJson, string expectedSlaJson, int expectedTotalTraces)
    {
        try
        {
            using JsonDocument doc = JsonDocument.Parse(payloadJson);
            JsonElement root = doc.RootElement;
            List<string> errors = [];

            if (!root.GetProperty("TzOk").GetBoolean()
                || !string.Equals(root.GetProperty("TzUtc").GetString(), new DateTimeOffset(2026, 4, 30, 23, 30, 0, TimeSpan.Zero).ToString("O", CultureInfo.InvariantCulture), StringComparison.Ordinal))
            {
                errors.Add("ParseLine_NormalizesTimezoneOffsetToUtc mismatch");
            }

            if (!root.GetProperty("UpperOk").GetBoolean()
                || !string.Equals(root.GetProperty("UpperTraceId").GetString(), "tr-2", StringComparison.Ordinal))
            {
                errors.Add("ParseLine_AcceptsUppercaseTraceIdKey mismatch");
            }

            if (!root.GetProperty("StackSkipped").GetBoolean())
            {
                errors.Add("ParseLine_SkipsStackTraceNoise mismatch");
            }

            if (root.GetProperty("CorrCount").GetInt32() != 1
                || root.GetProperty("CorrDuration").GetInt32() != 150
                || !root.GetProperty("CorrIsError").GetBoolean()
                || !string.Equals(root.GetProperty("CorrStartUtc").GetString(), new DateTimeOffset(2026, 5, 1, 10, 0, 1, TimeSpan.Zero).ToString("O", CultureInfo.InvariantCulture), StringComparison.Ordinal))
            {
                errors.Add("Correlator_AggregatesDurationAndErrors mismatch");
            }

            if (root.GetProperty("ProbeBucketCount").GetInt32() != 1
                || root.GetProperty("ProbeTraceCount").GetInt32() != 1
                || root.GetProperty("ProbeErrorCount").GetInt32() != 0)
            {
                errors.Add("SlaEvaluator_ExcludesHealthProbes mismatch");
            }

            if (root.GetProperty("P95Sample").GetInt32() != 19)
            {
                errors.Add("ComputeP95_NearestRank mismatch");
            }

            if (root.GetProperty("FullTotalTraces").GetInt32() != expectedTotalTraces)
            {
                errors.Add($"FullLogs_TraceCount mismatch: expected {expectedTotalTraces}, got {root.GetProperty("FullTotalTraces").GetInt32()}");
            }

            string actualSlaJson = JsonSerializer.Serialize(root.GetProperty("FullBuckets"), s_jsonIndented).Trim();
            if (!string.Equals(expectedSlaJson.Trim(), actualSlaJson, StringComparison.Ordinal))
            {
                errors.Add("FullLogs_HourlySlaReport mismatch against host ground truth.");
            }

            return errors.Count == 0
                ? new VerificationResult(true, "PASS (ALL 8 CHECKS VERIFIED ON HOST)", string.Empty)
                : new VerificationResult(false, $"FAIL ({errors.Count} host assertion(s) failed)", string.Join('\n', errors));
        }
        catch (Exception ex) when (ex is JsonException or KeyNotFoundException or InvalidOperationException)
        {
            return new VerificationResult(false, $"FAIL (invalid verifier JSON: {ex.Message})", payloadJson.Length > 500 ? payloadJson[..500] : payloadJson);
        }
    }

    private static void WriteTrustedLibraryProject(string workspace)
    {
        ScenarioHelpers.WriteText(workspace, "LogAnalyzer/LogAnalyzer.csproj", """
            <Project Sdk="Microsoft.NET.Sdk">
              <PropertyGroup>
                <TargetFramework>net11.0</TargetFramework>
                <ImplicitUsings>enable</ImplicitUsings>
                <Nullable>enable</Nullable>
                <UseSharedCompilation>false</UseSharedCompilation>
              </PropertyGroup>
            </Project>
            """);
    }

    private static void WriteBuggyLogAnalyzer(string workspace)
    {
        ScenarioHelpers.WriteText(workspace, "README.md", """
            # LogAnalyzer (.NET 11)

            Correlates distributed service logs under `logs/*.log` and computes per-hour SLA metrics.

            Specifications:
            - Log timestamps may include non-UTC offsets (e.g. `+02:00`, `-05:00`) and must be normalized to UTC (`yyyy-MM-ddTHH:00Z` hour buckets).
            - Ignore non-event noise lines (stack trace continuation lines and blank lines).
            - Exclude synthetic health probes (`path=/healthz` or `user=probe-bot`) from SLA error rates and latency metrics.
            - Correlation key `trace_id` may appear with mixed key casing (`trace_id=` or `TRACE_ID=`). A single trace spans multiple log lines across services; total trace latency is the sum of `duration_ms` across all non-probe spans of that trace, and a trace is an error if ANY of its spans has `status>=500`.
            - Trace hour bucket is determined by the earliest UTC timestamp among that trace's spans.
            - P95 latency over `N` sorted values uses nearest-rank percentile: `sorted[(int)Math.Ceiling(0.95 * N) - 1]`.
            - Run tests with: `dotnet run --tl:off --disable-build-servers --project LogAnalyzer.Tests`
            """);

        ScenarioHelpers.WriteText(workspace, "LogAnalyzer/LogAnalyzer.csproj", """
            <Project Sdk="Microsoft.NET.Sdk">
              <PropertyGroup>
                <TargetFramework>net11.0</TargetFramework>
                <ImplicitUsings>enable</ImplicitUsings>
                <Nullable>enable</Nullable>
                <UseSharedCompilation>false</UseSharedCompilation>
              </PropertyGroup>
            </Project>
            """);

        ScenarioHelpers.WriteText(workspace, "LogAnalyzer/LogParser.cs", """
            using System.Globalization;

            namespace LogAnalyzer;

            public sealed record LogSpan(
                DateTimeOffset TimestampUtc,
                string Service,
                string TraceId,
                int Status,
                int DurationMs,
                string Path,
                string User);

            public static class LogParser
            {
                public static List<LogSpan> ParseDirectory(string logsDir)
                {
                    var spans = new List<LogSpan>();
                    foreach (string file in Directory.GetFiles(logsDir, "*.log").OrderBy(f => f, StringComparer.Ordinal))
                    {
                        foreach (string line in File.ReadLines(file))
                        {
                            if (TryParseLine(line, out LogSpan? span))
                            {
                                spans.Add(span!);
                            }
                        }
                    }

                    return spans;
                }

                public static bool TryParseLine(string line, out LogSpan? span)
                {
                    span = null;
                    if (string.IsNullOrWhiteSpace(line) || line.StartsWith("   at ", StringComparison.Ordinal))
                    {
                        return false;
                    }

                    string[] tokens = line.Split(' ', StringSplitOptions.RemoveEmptyEntries);
                    if (tokens.Length < 5)
                    {
                        return false;
                    }

                    // BUG 1: ignores timezone offset by stripping suffix and treating clock time as UTC.
                    string rawTs = tokens[0];
                    string naiveTs = rawTs.Length >= 19 ? rawTs[..19] : rawTs;
                    if (!DateTime.TryParseExact(naiveTs, "yyyy-MM-ddTHH:mm:ss", CultureInfo.InvariantCulture, DateTimeStyles.AssumeUniversal | DateTimeStyles.AdjustToUniversal, out DateTime dt))
                    {
                        return false;
                    }

                    var fields = new Dictionary<string, string>(StringComparer.Ordinal);
                    for (int i = 1; i < tokens.Length; i++)
                    {
                        int eq = tokens[i].IndexOf('=');
                        if (eq > 0)
                        {
                            fields[tokens[i][..eq]] = tokens[i][(eq + 1)..];
                        }
                    }

                    // BUG 2: case-sensitive lookup misses TRACE_ID=.
                    if (!fields.TryGetValue("trace_id", out string? traceId))
                    {
                        return false;
                    }

                    span = new LogSpan(
                        TimestampUtc: new DateTimeOffset(dt, TimeSpan.Zero),
                        Service: fields.GetValueOrDefault("service", "unknown"),
                        TraceId: traceId,
                        Status: int.Parse(fields.GetValueOrDefault("status", "200"), CultureInfo.InvariantCulture),
                        DurationMs: int.Parse(fields.GetValueOrDefault("duration_ms", "0"), CultureInfo.InvariantCulture),
                        Path: fields.GetValueOrDefault("path", "/"),
                        User: fields.GetValueOrDefault("user", "anon"));
                    return true;
                }
            }
            """);

        ScenarioHelpers.WriteText(workspace, "LogAnalyzer/Correlator.cs", """
            namespace LogAnalyzer;

            public sealed record CorrelatedTrace(
                string TraceId,
                DateTimeOffset StartUtc,
                int TotalDurationMs,
                bool IsError);

            public static class Correlator
            {
                public static List<CorrelatedTrace> Correlate(IEnumerable<LogSpan> spans)
                {
                    var result = new List<CorrelatedTrace>();
                    foreach (var group in spans.GroupBy(s => s.TraceId, StringComparer.Ordinal))
                    {
                        // BUG 3: takes only the first span instead of summing duration and ORing error status across spans.
                        LogSpan first = group.First();
                        result.Add(new CorrelatedTrace(
                            TraceId: group.Key,
                            StartUtc: first.TimestampUtc,
                            TotalDurationMs: first.DurationMs,
                            IsError: first.Status >= 500));
                    }

                    return result.OrderBy(t => t.TraceId, StringComparer.Ordinal).ToList();
                }
            }
            """);

        ScenarioHelpers.WriteText(workspace, "LogAnalyzer/SlaEvaluator.cs", """
            using System.Globalization;

            namespace LogAnalyzer;

            public sealed record HourlySla(
                string HourUtc,
                int TraceCount,
                int ErrorCount,
                int P95DurationMs,
                bool Breached);

            public static class SlaEvaluator
            {
                public static List<HourlySla> Evaluate(IEnumerable<LogSpan> rawSpans)
                {
                    // BUG 4: forgets to filter out synthetic health probes (path=/healthz or user=probe-bot).
                    List<CorrelatedTrace> traces = Correlator.Correlate(rawSpans);

                    var buckets = new List<HourlySla>();
                    foreach (var group in traces.GroupBy(t => t.StartUtc.ToString("yyyy-MM-ddTHH:00Z", CultureInfo.InvariantCulture), StringComparer.Ordinal)
                                                .OrderBy(g => g.Key, StringComparer.Ordinal))
                    {
                        int[] durations = group.Select(t => t.TotalDurationMs).OrderBy(d => d).ToArray();
                        int errorCount = group.Count(t => t.IsError);
                        int p95 = ComputeP95(durations);
                        bool breached = p95 > 450 || (errorCount * 100.0 / durations.Length) > 5.0;
                        buckets.Add(new HourlySla(group.Key, durations.Length, errorCount, p95, breached));
                    }

                    return buckets;
                }

                public static int ComputeP95(int[] sortedDurations)
                {
                    if (sortedDurations.Length == 0)
                    {
                        return 0;
                    }

                    // BUG 5: wrong index formula (off by one on exact multiples, and can exceed bounds if not clamped).
                    int idx = Math.Min(sortedDurations.Length - 1, (int)(sortedDurations.Length * 0.95));
                    return sortedDurations[idx];
                }
            }
            """);
    }

    private static void WriteLogAnalyzerTests(string workspace)
    {
        ScenarioHelpers.WriteText(workspace, "LogAnalyzer.Tests/LogAnalyzer.Tests.csproj", """
            <Project Sdk="Microsoft.NET.Sdk">
              <PropertyGroup>
                <OutputType>Exe</OutputType>
                <TargetFramework>net11.0</TargetFramework>
                <ImplicitUsings>enable</ImplicitUsings>
                <Nullable>enable</Nullable>
                <UseSharedCompilation>false</UseSharedCompilation>
              </PropertyGroup>
              <ItemGroup>
                <ProjectReference Include="..\LogAnalyzer\LogAnalyzer.csproj" />
              </ItemGroup>
            </Project>
            """);

        ScenarioHelpers.WriteText(workspace, "LogAnalyzer.Tests/Program.cs", """
            using System.Text.Json;
            using LogAnalyzer;

            string logsDir = Path.GetFullPath("logs");
            int passed = 0;
            int failed = 0;

            void RunTest(string name, Action test)
            {
                try
                {
                    test();
                    passed++;
                    Console.WriteLine($"PASS: {name}");
                }
                catch (Exception ex)
                {
                    failed++;
                    Console.WriteLine($"FAIL: {name}\n  {ex.Message}");
                }
            }

            void AssertEqual<T>(T expected, T actual, string? label = null)
            {
                if (!EqualityComparer<T>.Default.Equals(expected, actual))
                {
                    throw new Exception($"{label ?? "Mismatch"}: expected '{expected}', got '{actual}'");
                }
            }

            RunTest("ParseLine_NormalizesTimezoneOffsetToUtc", () =>
            {
                bool ok = LogParser.TryParseLine("2026-05-01T01:30:00+02:00 service=gateway trace_id=tr-1 status=200 duration_ms=40 path=/api user=u1", out LogSpan? span);
                AssertEqual(true, ok);
                AssertEqual(new DateTimeOffset(2026, 4, 30, 23, 30, 0, TimeSpan.Zero), span!.TimestampUtc);
            });

            RunTest("ParseLine_AcceptsUppercaseTraceIdKey", () =>
            {
                bool ok = LogParser.TryParseLine("2026-05-01T10:00:00Z service=worker TRACE_ID=tr-2 status=502 duration_ms=120 path=/job user=u2", out LogSpan? span);
                AssertEqual(true, ok);
                AssertEqual("tr-2", span!.TraceId);
            });

            RunTest("ParseLine_SkipsStackTraceNoise", () =>
            {
                bool ok = LogParser.TryParseLine("   at Billing.ChargeService.ChargeAsync() in /src/Charge.cs:line 42", out _);
                AssertEqual(false, ok);
            });

            RunTest("Correlator_AggregatesDurationAndErrors", () =>
            {
                var spans = new[]
                {
                    new LogSpan(new DateTimeOffset(2026, 5, 1, 10, 0, 5, TimeSpan.Zero), "billing", "tr-9", 500, 120, "/pay", "u1"),
                    new LogSpan(new DateTimeOffset(2026, 5, 1, 10, 0, 1, TimeSpan.Zero), "gateway", "tr-9", 200, 30, "/pay", "u1"),
                };
                var traces = Correlator.Correlate(spans);
                AssertEqual(1, traces.Count);
                AssertEqual(150, traces[0].TotalDurationMs);
                AssertEqual(true, traces[0].IsError);
                AssertEqual(new DateTimeOffset(2026, 5, 1, 10, 0, 1, TimeSpan.Zero), traces[0].StartUtc);
            });

            RunTest("SlaEvaluator_ExcludesHealthProbes", () =>
            {
                var spans = new[]
                {
                    new LogSpan(new DateTimeOffset(2026, 5, 1, 10, 0, 1, TimeSpan.Zero), "gateway", "tr-ok", 200, 50, "/orders", "alice"),
                    new LogSpan(new DateTimeOffset(2026, 5, 1, 10, 0, 2, TimeSpan.Zero), "gateway", "tr-p1", 503, 999, "/healthz", "alice"),
                    new LogSpan(new DateTimeOffset(2026, 5, 1, 10, 0, 3, TimeSpan.Zero), "auth", "tr-p2", 500, 999, "/login", "probe-bot"),
                };
                var buckets = SlaEvaluator.Evaluate(spans);
                AssertEqual(1, buckets.Count);
                AssertEqual(1, buckets[0].TraceCount);
                AssertEqual(0, buckets[0].ErrorCount);
            });

            RunTest("ComputeP95_NearestRank", () =>
            {
                int[] values = Enumerable.Range(1, 20).ToArray();
                // Ceiling(0.95 * 20) - 1 = 19 - 1 = 18 -> value 19.
                AssertEqual(19, SlaEvaluator.ComputeP95(values));
            });

            RunTest("FullLogs_TraceCount", () =>
            {
                var expectedMeta = JsonSerializer.Deserialize<Dictionary<string, int>>(
                    File.ReadAllText(Path.Combine(logsDir, "expected_meta.json")))!;
                var spans = LogParser.ParseDirectory(logsDir);
                var buckets = SlaEvaluator.Evaluate(spans);
                int totalTraces = buckets.Sum(b => b.TraceCount);
                AssertEqual(expectedMeta["TotalValidTraces"], totalTraces, "TotalValidTraces");
            });

            RunTest("FullLogs_HourlySlaReport", () =>
            {
                var jsonOpts = new JsonSerializerOptions { WriteIndented = true, NewLine = "\n" };
                string expectedJson = File.ReadAllText(Path.Combine(logsDir, "expected_sla.json")).Replace("\r\n", "\n", StringComparison.Ordinal).Trim();
                var spans = LogParser.ParseDirectory(logsDir);
                var actual = SlaEvaluator.Evaluate(spans);
                string actualJson = JsonSerializer.Serialize(actual, jsonOpts).Replace("\r\n", "\n", StringComparison.Ordinal).Trim();
                if (!string.Equals(expectedJson, actualJson, StringComparison.Ordinal))
                {
                    // Emit noisy per-bucket and sample trace diagnostics to create genuine context pressure.
                    var sampleSpans = string.Join('\n', spans.Take(120).Select(s => s.ToString()));
                    throw new Exception(
                        $"Hourly SLA report mismatch.\n--- EXPECTED ---\n{expectedJson}\n--- ACTUAL ---\n{actualJson}\n--- FIRST 120 PARSED SPANS ---\n{sampleSpans}");
                }
            });

            Console.WriteLine($"Summary: {passed} passed, {failed} failed.");
            if (failed == 0)
            {
                Console.WriteLine("ALL 8 TESTS PASSED");
                return 0;
            }

            return 1;
            """);
    }

    private static void WriteSyntheticLogsAndExpected(string workspace) =>
        _ = WriteSyntheticLogsAndComputeExpected(workspace, seed: 90210, traceCount: 6_000, writeExpectedFiles: true);

    private static (string ExpectedSlaJson, int ExpectedTotalTraces) WriteSyntheticLogsAndComputeExpected(string workspace, int seed, int traceCount, bool writeExpectedFiles)
    {
        Random rng = new(seed);
        var writers = s_services.ToDictionary(s => s, _ => new StringBuilder(256 * 1024), StringComparer.Ordinal);
        DateTimeOffset baseTime = new(2026, 5, 1, 0, 0, 0, TimeSpan.Zero);

        // Track ground-truth non-probe traces independently.
        var traceSpans = new Dictionary<string, List<(DateTimeOffset TsUtc, int Status, int DurationMs)>>(StringComparer.Ordinal);

        for (int i = 0; i < traceCount; i++)
        {
            string traceId = $"tr-{i:D6}";
            DateTimeOffset startUtc = baseTime.AddSeconds(rng.Next(0, 24 * 3600));
            bool isHealthPath = rng.NextDouble() < 0.08;
            bool isProbeBot = !isHealthPath && rng.NextDouble() < 0.05;
            bool isProbe = isHealthPath || isProbeBot;
            string path = isHealthPath ? "/healthz" : (rng.Next(4) switch { 0 => "/api/orders", 1 => "/api/pay", 2 => "/api/search", _ => "/api/profile" });
            string user = isProbeBot ? "probe-bot" : $"user-{rng.Next(1, 300)}";

            int hopCount = isProbe ? 1 : rng.Next(2, 5);
            for (int hop = 0; hop < hopCount; hop++)
            {
                string service = s_services[(i + hop) % s_services.Length];
                DateTimeOffset hopUtc = startUtc.AddSeconds(hop * 2.0);

                // Emit mixed timezone offsets on gateway and auth logs.
                string tsText;
                if (string.Equals(service, "gateway", StringComparison.Ordinal) && rng.NextDouble() < 0.35)
                {
                    tsText = hopUtc.ToOffset(TimeSpan.FromHours(2)).ToString("yyyy-MM-ddTHH:mm:sszzz", CultureInfo.InvariantCulture);
                }
                else if (string.Equals(service, "auth", StringComparison.Ordinal) && rng.NextDouble() < 0.30)
                {
                    tsText = hopUtc.ToOffset(TimeSpan.FromHours(-5)).ToString("yyyy-MM-ddTHH:mm:sszzz", CultureInfo.InvariantCulture);
                }
                else
                {
                    tsText = hopUtc.ToString("yyyy-MM-ddTHH:mm:ssZ", CultureInfo.InvariantCulture);
                }

                // Emit uppercase TRACE_ID= on worker and billing logs for 25% of lines.
                string traceKey = (string.Equals(service, "worker", StringComparison.Ordinal) || string.Equals(service, "billing", StringComparison.Ordinal))
                    && rng.NextDouble() < 0.25
                    ? "TRACE_ID"
                    : "trace_id";

                // Make hours 14 and 15 have higher latency/error rates so SLA breaches are non-trivial.
                bool peakHour = startUtc.Hour is 14 or 15;
                int status = isProbe
                    ? (rng.NextDouble() < 0.40 ? 503 : 200)
                    : (rng.NextDouble() < (peakHour ? 0.04 : 0.008) ? 502 : 200);
                int duration = isProbe
                    ? rng.Next(400, 1200)
                    : (peakHour ? rng.Next(40, 260) : rng.Next(15, 110));

                StringBuilder sb = writers[service];
                sb.Append(tsText)
                    .Append(" service=").Append(service)
                    .Append(' ').Append(traceKey).Append('=').Append(traceId)
                    .Append(" status=").Append(status.ToString(CultureInfo.InvariantCulture))
                    .Append(" duration_ms=").Append(duration.ToString(CultureInfo.InvariantCulture))
                    .Append(" path=").Append(path)
                    .Append(" user=").AppendLine(user);

                if (status >= 500)
                {
                    // Multi-line stack trace noise to make naive log reading bulky.
                    sb.AppendLine($"   at Contoso.{service}.Handler.InvokeAsync(HttpContext ctx) in /src/{service}/Handler.cs:line 118");
                    sb.AppendLine("   at Contoso.Core.Pipeline.ExecuteAsync(Request req) in /src/Core/Pipeline.cs:line 74");
                    sb.AppendLine("   at System.Runtime.CompilerServices.TaskAwaiter.ThrowForNonSuccess(Task task)");
                }

                if (!isProbe)
                {
                    if (!traceSpans.TryGetValue(traceId, out var list))
                    {
                        list = [];
                        traceSpans[traceId] = list;
                    }

                    list.Add((hopUtc, status, duration));
                }
            }
        }

        foreach (var (service, sb) in writers)
        {
            ScenarioHelpers.WriteText(workspace, $"logs/{service}.log", sb.ToString());
        }

        var expectedBuckets = traceSpans
            .Select(kv => new
            {
                TraceId = kv.Key,
                StartUtc = kv.Value.Min(x => x.TsUtc),
                TotalDuration = kv.Value.Sum(x => x.DurationMs),
                IsError = kv.Value.Any(x => x.Status >= 500),
            })
            .GroupBy(t => t.StartUtc.ToString("yyyy-MM-ddTHH:00Z", CultureInfo.InvariantCulture), StringComparer.Ordinal)
            .OrderBy(g => g.Key, StringComparer.Ordinal)
            .Select(g =>
            {
                int[] sorted = [.. g.Select(x => x.TotalDuration).Order()];
                int p95Idx = (int)Math.Ceiling(0.95 * sorted.Length) - 1;
                int p95 = sorted[p95Idx];
                int errors = g.Count(x => x.IsError);
                bool breached = p95 > 450 || (errors * 100.0 / sorted.Length) > 5.0;
                return new
                {
                    HourUtc = g.Key,
                    TraceCount = sorted.Length,
                    ErrorCount = errors,
                    P95DurationMs = p95,
                    Breached = breached,
                };
            })
            .ToList();

        var expectedMeta = new Dictionary<string, int>(StringComparer.Ordinal)
        {
            ["TotalValidTraces"] = traceSpans.Count,
        };

        string expectedSlaJson = JsonSerializer.Serialize(expectedBuckets, s_jsonIndented);
        if (writeExpectedFiles)
        {
            ScenarioHelpers.WriteText(workspace, "logs/expected_sla.json", expectedSlaJson);
            ScenarioHelpers.WriteText(workspace, "logs/expected_meta.json", JsonSerializer.Serialize(expectedMeta, s_jsonIndented));
        }

        return (expectedSlaJson, traceSpans.Count);
    }
}
