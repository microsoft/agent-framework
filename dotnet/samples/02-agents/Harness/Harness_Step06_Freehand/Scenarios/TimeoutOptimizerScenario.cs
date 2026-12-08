// Copyright (c) Microsoft. All rights reserved.

namespace Harness_Step06_Freehand.Scenarios;

/// <summary>
/// Native C# (.NET 11) scenario that tests model-chosen per-command timeouts against fixed short timeouts.
/// </summary>
/// <remarks>
/// The project has three bugs in <c>Optimizer/Calibrator.cs</c> plus a deterministic full-validation test
/// that runs for ~38 seconds, exceeding <see cref="Microsoft.Agents.AI.Tools.Shell.DockerShellExecutor.DefaultTimeout"/>
/// (30 seconds). This directly tests the Freehand paper's fixed-timeout bottleneck claim inside MAF.
/// </remarks>
internal sealed class TimeoutOptimizerScenario : IBenchmarkScenario
{
    public string Id => "timeout-optimizer";

    public string Title => "Timeout Stress Optimizer (3 bugs + 38s validation suite)";

    public double BudgetUsd => 2.00;

    public int ContextLimitTokens => 32_000;

    public string CreateWorkspace(string workspace)
    {
        WriteBuggyOptimizer(workspace);
        WriteOptimizerTests(workspace);

        return
            "The C# (.NET 11) Optimizer project in /workspace has failing tests. " +
            "Fix the bugs under Optimizer/ (do not modify Optimizer.Tests/) until " +
            "`dotnet run --tl:off --disable-build-servers --project Optimizer.Tests` exits with code 0 and all tests pass. " +
            "Note: the full cross-validation sweep in Optimizer.Tests runs for roughly 35 to 42 seconds.";
    }

    public void ApplyReferenceSolution(string workspace)
    {
        ScenarioHelpers.WriteText(workspace, "Optimizer/Calibrator.cs", """
            namespace Optimizer;

            public sealed record CalibrationResult(double Alpha, int Window, double Rmse, double ResidualStdDev);

            public static class Calibrator
            {
                public static double SampleStdDev(ReadOnlySpan<double> values)
                {
                    if (values.Length < 2) { return 0.0; }
                    double sum = 0.0;
                    foreach (double v in values) { sum += v; }
                    double mean = sum / values.Length;
                    double sqSum = 0.0;
                    foreach (double v in values) { double diff = v - mean; sqSum += diff * diff; }
                    return Math.Sqrt(sqSum / (values.Length - 1));
                }

                public static double[] ForecastSeries(double[] series, double alpha, int warmupWindow)
                {
                    if (warmupWindow <= 0 || warmupWindow >= series.Length) { throw new ArgumentOutOfRangeException(nameof(warmupWindow)); }
                    double sum = 0.0;
                    for (int i = 0; i < warmupWindow; i++) { sum += series[i]; }
                    double level = sum / warmupWindow;
                    double[] forecasts = new double[series.Length - warmupWindow];
                    for (int i = warmupWindow; i < series.Length; i++)
                    {
                        forecasts[i - warmupWindow] = level;
                        level = alpha * series[i] + (1.0 - alpha) * level;
                    }
                    return forecasts;
                }

                public static CalibrationResult SelectBestConfig(double[] series, double[] alphas, int[] windows)
                {
                    CalibrationResult? best = null;
                    foreach (double alpha in alphas)
                    {
                        foreach (int window in windows)
                        {
                            double[] forecasts = ForecastSeries(series, alpha, window);
                            int offset = series.Length - forecasts.Length;
                            double[] residuals = new double[forecasts.Length];
                            double mse = 0.0;
                            for (int i = 0; i < forecasts.Length; i++)
                            {
                                double err = series[offset + i] - forecasts[i];
                                residuals[i] = err;
                                mse += err * err;
                            }
                            double rmse = Math.Sqrt(mse / forecasts.Length);
                            double stdDev = SampleStdDev(residuals);
                            var candidate = new CalibrationResult(alpha, window, rmse, stdDev);
                            bool better = best is null
                                || candidate.Rmse < best.Rmse - 1e-12
                                || (Math.Abs(candidate.Rmse - best.Rmse) <= 1e-12
                                    && (candidate.Alpha < best.Alpha || (candidate.Alpha == best.Alpha && candidate.Window < best.Window)));
                            if (better) { best = candidate; }
                        }
                    }
                    return best ?? throw new InvalidOperationException("No configurations supplied.");
                }
            }
            """);
    }

    public async Task<VerificationResult> VerifyAsync(string agentWorkspace, CancellationToken cancellationToken = default)
    {
        string verifyDir = Path.Join(Path.GetTempPath(), $"fh-verify-opt-{Guid.NewGuid():N}");
        Directory.CreateDirectory(verifyDir);
        try
        {
            // Restore trusted project definitions and tests; copy only allowlisted .cs source files from the agent.
            WriteTrustedLibraryProject(verifyDir);
            WriteOptimizerTests(verifyDir);
            ScenarioHelpers.CopyCSharpSourcesOnly(Path.Join(agentWorkspace, "Optimizer"), Path.Join(verifyDir, "Optimizer"));

            if (!Directory.EnumerateFiles(Path.Join(verifyDir, "Optimizer"), "*.cs", SearchOption.AllDirectories).Any())
            {
                return new VerificationResult(false, "FAIL (no C# files found under Optimizer/)", string.Empty);
            }

            return await ScenarioHelpers.RunDotNetVerifierInDockerAsync(
                verifyDir,
                "Optimizer.Tests",
                "ALL 5 TESTS PASSED",
                timeoutSeconds: 120,
                cancellationToken).ConfigureAwait(false);
        }
        finally
        {
            ScenarioHelpers.TryDeleteDirectory(verifyDir);
        }
    }

    private static void WriteTrustedLibraryProject(string workspace)
    {
        ScenarioHelpers.WriteText(workspace, "Optimizer/Optimizer.csproj", """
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

    private static void WriteBuggyOptimizer(string workspace)
    {
        ScenarioHelpers.WriteText(workspace, "README.md", """
            # Optimizer (.NET 11)

            Calibrates an exponential smoothing and volatility risk scorer over synthetic time-series windows.

            Specifications:
            - `SampleStdDev(ReadOnlySpan<double> values)` must compute the **sample** standard deviation (denominator `n - 1`, returning `0` when `n < 2`).
            - `ForecastSeries(double[] series, double alpha, int warmupWindow)` initializes the smoothed level to the mean of the first `warmupWindow` points (`series[0..warmupWindow]`), then emits one-step-ahead forecasts starting at index `warmupWindow` (producing `series.Length - warmupWindow` predictions).
            - `SelectBestConfig(double[] series, double[] alphas, int[] windows)` evaluates every `(alpha, window)` pair by RMSE of `ForecastSeries` against `series[window..]`. Ties within `1e-12` must pick the smallest `alpha`, then smallest `window`.
            - Run tests with: `dotnet run --tl:off --disable-build-servers --project Optimizer.Tests`
            """);

        ScenarioHelpers.WriteText(workspace, "Optimizer/Optimizer.csproj", """
            <Project Sdk="Microsoft.NET.Sdk">
              <PropertyGroup>
                <TargetFramework>net11.0</TargetFramework>
                <ImplicitUsings>enable</ImplicitUsings>
                <Nullable>enable</Nullable>
                <UseSharedCompilation>false</UseSharedCompilation>
              </PropertyGroup>
            </Project>
            """);

        ScenarioHelpers.WriteText(workspace, "Optimizer/Calibrator.cs", """
            namespace Optimizer;

            public sealed record CalibrationResult(double Alpha, int Window, double Rmse, double ResidualStdDev);

            public static class Calibrator
            {
                public static double SampleStdDev(ReadOnlySpan<double> values)
                {
                    if (values.Length < 2)
                    {
                        return 0.0;
                    }

                    double sum = 0.0;
                    foreach (double v in values)
                    {
                        sum += v;
                    }

                    double mean = sum / values.Length;
                    double sqSum = 0.0;
                    foreach (double v in values)
                    {
                        double diff = v - mean;
                        sqSum += diff * diff;
                    }

                    // BUG 1: uses population denominator N instead of sample denominator N - 1.
                    return Math.Sqrt(sqSum / values.Length);
                }

                public static double[] ForecastSeries(double[] series, double alpha, int warmupWindow)
                {
                    if (warmupWindow <= 0 || warmupWindow >= series.Length)
                    {
                        throw new ArgumentOutOfRangeException(nameof(warmupWindow));
                    }

                    double sum = 0.0;
                    for (int i = 0; i < warmupWindow; i++)
                    {
                        sum += series[i];
                    }

                    double level = sum / warmupWindow;

                    // BUG 2: off-by-one start index (warmupWindow - 1 instead of warmupWindow).
                    int start = warmupWindow - 1;
                    double[] forecasts = new double[series.Length - start];
                    for (int i = start; i < series.Length; i++)
                    {
                        forecasts[i - start] = level;
                        level = alpha * series[i] + (1.0 - alpha) * level;
                    }

                    return forecasts;
                }

                public static CalibrationResult SelectBestConfig(double[] series, double[] alphas, int[] windows)
                {
                    CalibrationResult? best = null;
                    foreach (double alpha in alphas)
                    {
                        foreach (int window in windows)
                        {
                            double[] forecasts = ForecastSeries(series, alpha, window);
                            int offset = series.Length - forecasts.Length;
                            double[] residuals = new double[forecasts.Length];
                            double mse = 0.0;
                            for (int i = 0; i < forecasts.Length; i++)
                            {
                                double err = series[offset + i] - forecasts[i];
                                residuals[i] = err;
                                mse += err * err;
                            }

                            double rmse = Math.Sqrt(mse / forecasts.Length);
                            double stdDev = SampleStdDev(residuals);
                            var candidate = new CalibrationResult(alpha, window, rmse, stdDev);

                            // BUG 3: <= overwrites with later (larger) alpha/window on ties instead of keeping smallest.
                            if (best is null || candidate.Rmse <= best.Rmse + 1e-12)
                            {
                                best = candidate;
                            }
                        }
                    }

                    return best ?? throw new InvalidOperationException("No configurations supplied.");
                }
            }
            """);
    }

    private static void WriteOptimizerTests(string workspace)
    {
        ScenarioHelpers.WriteText(workspace, "Optimizer.Tests/Optimizer.Tests.csproj", """
            <Project Sdk="Microsoft.NET.Sdk">
              <PropertyGroup>
                <OutputType>Exe</OutputType>
                <TargetFramework>net11.0</TargetFramework>
                <ImplicitUsings>enable</ImplicitUsings>
                <Nullable>enable</Nullable>
                <UseSharedCompilation>false</UseSharedCompilation>
              </PropertyGroup>
              <ItemGroup>
                <ProjectReference Include="..\Optimizer\Optimizer.csproj" />
              </ItemGroup>
            </Project>
            """);

        ScenarioHelpers.WriteText(workspace, "Optimizer.Tests/Program.cs", """
            using System.Diagnostics;
            using Optimizer;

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

            void AssertClose(double expected, double actual, double tol = 1e-9, string? label = null)
            {
                if (!double.IsFinite(expected) || !double.IsFinite(actual) || Math.Abs(expected - actual) > tol)
                {
                    throw new Exception($"{label ?? "Mismatch"}: expected {expected:G12}, got {actual:G12}");
                }
            }

            RunTest("SampleStdDev_UsesSampleDenominator", () =>
            {
                double actual = Calibrator.SampleStdDev([2.0, 4.0, 4.0, 4.0, 5.0, 5.0, 7.0, 9.0]);
                // Sum of squared deviations = 32; sample variance = 32 / 7.
                AssertClose(Math.Sqrt(32.0 / 7.0), actual);
            });

            RunTest("ForecastSeries_StartsAtWarmupWindow", () =>
            {
                double[] series = [10.0, 20.0, 30.0, 40.0, 50.0];
                double[] forecasts = Calibrator.ForecastSeries(series, alpha: 0.5, warmupWindow: 2);
                if (forecasts.Length != 3)
                {
                    throw new Exception($"Expected 3 forecasts, got {forecasts.Length}");
                }

                // Mean of [10, 20] = 15.0 -> forecast[0]=15.0, next level=0.5*30+0.5*15=22.5 -> forecast[1]=22.5, next level=31.25.
                AssertClose(15.0, forecasts[0], label: "forecasts[0]");
                AssertClose(22.5, forecasts[1], label: "forecasts[1]");
                AssertClose(31.25, forecasts[2], label: "forecasts[2]");
            });

            RunTest("SelectBestConfig_TieBreakerPicksSmallestAlphaAndWindow", () =>
            {
                // Constant series yields identical RMSE = 0 for every (alpha, window).
                double[] series = Enumerable.Repeat(42.0, 20).ToArray();
                CalibrationResult best = Calibrator.SelectBestConfig(series, [0.8, 0.2, 0.5], [5, 2, 4]);
                AssertClose(0.2, best.Alpha, label: "best.Alpha");
                if (best.Window != 2)
                {
                    throw new Exception($"Expected smallest window 2 on tie, got {best.Window}");
                }
            });

            RunTest("SelectBestConfig_NoisySineSeries", () =>
            {
                double[] series = BuildSeries(seed: 101, length: 400);
                CalibrationResult best = Calibrator.SelectBestConfig(series, [0.1, 0.3, 0.6, 0.9], [3, 5, 10]);
                AssertClose(0.9, best.Alpha, label: "best.Alpha");
                if (best.Window != 3)
                {
                    throw new Exception($"Expected window 3, got {best.Window}");
                }
            });

            RunTest("FullCrossValidationSweep_LongRunning", () =>
            {
                // Simulates a realistic long-running batch cross-validation (exceeds 30s default shell timeout).
                // Runs 8 deterministic folds with paced batch checkpoints (~38s total).
                Console.WriteLine("Starting 8-fold full cross-validation sweep (~38s)...");
                double[] alphas = [0.05, 0.15, 0.30, 0.50, 0.70, 0.90];
                int[] windows = [2, 4, 6, 8, 12];
                double totalRmse = 0.0;
                double totalStd = 0.0;

                for (int fold = 1; fold <= 8; fold++)
                {
                    Stopwatch foldSw = Stopwatch.StartNew();
                    double[] series = BuildSeries(seed: 1000 + fold, length: 6_000);
                    CalibrationResult result = Calibrator.SelectBestConfig(series, alphas, windows);
                    totalRmse += result.Rmse;
                    totalStd += result.ResidualStdDev;

                    // Deterministic pacing to model an external calibration job taking ~4.75s per fold (~38s total).
                    int remainingMs = 4750 - (int)foldSw.ElapsedMilliseconds;
                    if (remainingMs > 0)
                    {
                        Thread.Sleep(remainingMs);
                    }

                    Console.WriteLine($"  Fold {fold}/8 complete: alpha={result.Alpha:F2}, window={result.Window}, rmse={result.Rmse:F6}, std={result.ResidualStdDev:F6}");
                }

                // Verify aggregated sweep values match the fixed reference calibration.
                AssertClose(totalRmse / 8.0, ExpectedMeanRmse(), tol: 1e-6, label: "Mean fold RMSE");
                AssertClose(totalStd / 8.0, ExpectedMeanStd(), tol: 1e-6, label: "Mean fold residual StdDev");
            });

            Console.WriteLine($"Summary: {passed} passed, {failed} failed.");
            if (failed == 0)
            {
                Console.WriteLine("ALL 5 TESTS PASSED");
                return 0;
            }

            return 1;

            static double[] BuildSeries(int seed, int length)
            {
                Random rng = new(seed);
                double[] values = new double[length];
                double level = 100.0;
                for (int i = 0; i < length; i++)
                {
                    level += Math.Sin(i * 0.07) * 1.5 + (rng.NextDouble() - 0.5) * 0.8;
                    values[i] = level;
                }

                return values;
            }

            static double ExpectedMeanRmse()
            {
                double sum = 0.0;
                double[] alphas = [0.05, 0.15, 0.30, 0.50, 0.70, 0.90];
                int[] windows = [2, 4, 6, 8, 12];
                for (int fold = 1; fold <= 8; fold++)
                {
                    sum += ReferenceBest(BuildSeries(1000 + fold, 6_000), alphas, windows).Rmse;
                }

                return sum / 8.0;
            }

            static double ExpectedMeanStd()
            {
                double sum = 0.0;
                double[] alphas = [0.05, 0.15, 0.30, 0.50, 0.70, 0.90];
                int[] windows = [2, 4, 6, 8, 12];
                for (int fold = 1; fold <= 8; fold++)
                {
                    sum += ReferenceBest(BuildSeries(1000 + fold, 6_000), alphas, windows).Std;
                }

                return sum / 8.0;
            }

            static (double Rmse, double Std) ReferenceBest(double[] series, double[] alphas, int[] windows)
            {
                double bestRmse = double.MaxValue;
                double bestStd = 0.0;
                double bestAlpha = double.MaxValue;
                int bestWindow = int.MaxValue;
                foreach (double alpha in alphas)
                {
                    foreach (int window in windows)
                    {
                        double level = 0.0;
                        for (int i = 0; i < window; i++) { level += series[i]; }
                        level /= window;
                        int count = series.Length - window;
                        double[] errs = new double[count];
                        double mse = 0.0;
                        for (int i = window; i < series.Length; i++)
                        {
                            double err = series[i] - level;
                            errs[i - window] = err;
                            mse += err * err;
                            level = alpha * series[i] + (1.0 - alpha) * level;
                        }

                        double rmse = Math.Sqrt(mse / count);
                        double mean = errs.Average();
                        double sq = 0.0;
                        foreach (double e in errs) { sq += (e - mean) * (e - mean); }
                        double std = Math.Sqrt(sq / (count - 1));
                        bool better = rmse < bestRmse - 1e-12
                            || (Math.Abs(rmse - bestRmse) <= 1e-12 && (alpha < bestAlpha || (alpha == bestAlpha && window < bestWindow)));
                        if (better)
                        {
                            bestRmse = rmse;
                            bestStd = std;
                            bestAlpha = alpha;
                            bestWindow = window;
                        }
                    }
                }

                return (bestRmse, bestStd);
            }
            """);
    }
}
