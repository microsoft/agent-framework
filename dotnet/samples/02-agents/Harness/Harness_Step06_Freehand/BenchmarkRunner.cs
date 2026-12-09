// Copyright (c) Microsoft. All rights reserved.

using System.Globalization;
using System.Text;
using System.Text.Json;
using Azure.AI.Projects;
using Harness_Step06_Freehand.Scenarios;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;

namespace Harness_Step06_Freehand;

/// <summary>
/// Full recorded telemetry and external verification outcome for a single benchmark trial.
/// </summary>
internal sealed record BenchmarkRunResult(
    string Model,
    string Arm,
    string ScenarioId,
    int Round,
    bool Passed,
    string VerificationSummary,
    string VerificationDetails,
    int Turns,
    int TotalToolCalls,
    Dictionary<string, int> ToolCallsByName,
    long FirstTurnInputTokens,
    long PeakContextTokens,
    long InputTokens,
    long CachedInputTokens,
    long OutputTokens,
    long ReasoningTokens,
    double EstimatedCostUsd,
    double ElapsedSeconds,
    bool BudgetExceeded,
    bool ContextLimitExceeded,
    int TranscriptEdits,
    int TranscriptRevertedEdits,
    int Compactions,
    string? ErrorMessage);

/// <summary>
/// Executes controlled head-to-head benchmarks across MAF harness arms, models, and native C# scenarios,
/// verifying every trial with an external tamper-resistant verifier and exporting JSON + Markdown reports.
/// </summary>
internal static class BenchmarkRunner
{
    private static readonly JsonSerializerOptions s_jsonIndented = new() { WriteIndented = true };

    public static IReadOnlyList<IBenchmarkScenario> AllScenarios { get; } =
    [
        new LedgerRepairScenario(),
        new TimeoutOptimizerScenario(),
        new NoisyTriageScenario(),
        new ComplianceAuditScenario(),
    ];

    /// <summary>
    /// Verifies offline (without any LLM calls) both deterministic <see cref="FileChatHistoryProvider"/>
    /// edit/recovery behavior AND that all four scenarios start failing and pass 100% with reference solutions.
    /// </summary>
    public static async Task<int> VerifyScenariosAsync(CancellationToken cancellationToken = default)
    {
        int failures = await HistoryRecoverySelfTests.RunAllAsync(cancellationToken).ConfigureAwait(false);

        Console.WriteLine("Verifying all 4 native C# (.NET 11) scenarios (initial FAIL + reference PASS)...");

        foreach (IBenchmarkScenario scenario in AllScenarios)
        {
            string ws = Path.Join(Path.GetTempPath(), $"fh-sanity-{SanitizePathSegment(scenario.Id)}-{Guid.NewGuid():N}");
            Directory.CreateDirectory(ws);
            try
            {
                _ = scenario.CreateWorkspace(ws);
                VerificationResult initial = await scenario.VerifyAsync(ws, cancellationToken).ConfigureAwait(false);
                if (initial.Passed)
                {
                    Console.WriteLine($"  [UNEXPECTED INITIAL PASS] {scenario.Id}: {initial.Summary}");
                    failures++;
                    continue;
                }

                scenario.ApplyReferenceSolution(ws);
                VerificationResult fixedResult = await scenario.VerifyAsync(ws, cancellationToken).ConfigureAwait(false);
                if (!fixedResult.Passed)
                {
                    Console.WriteLine($"  [UNEXPECTED REFERENCE FAIL] {scenario.Id}: {fixedResult.Summary}\n{fixedResult.Details}");
                    failures++;
                }
                else
                {
                    Console.WriteLine($"  [OK] {scenario.Id}: initial={initial.Summary} | reference={fixedResult.Summary}");
                }
            }
            finally
            {
                ScenarioHelpers.TryDeleteDirectory(ws);
            }
        }

        return failures == 0 ? 0 : 1;
    }

    /// <summary>
    /// Runs the requested benchmark matrix and writes <c>benchmark-results.json</c> and <c>benchmark-summary.md</c>.
    /// </summary>
    public static async Task<List<BenchmarkRunResult>> RunMatrixAsync(
        AIProjectClient projectClient,
        IReadOnlyList<string> models,
        IReadOnlyList<HarnessArm> arms,
        IReadOnlyList<IBenchmarkScenario> scenarios,
        int rounds,
        ReasoningEffort? reasoningEffort,
        string outputDirectory,
        int? contextWindowOverride = null,
        CancellationToken cancellationToken = default)
    {
        Directory.CreateDirectory(outputDirectory);
        string resultsJsonPath = Path.Join(outputDirectory, "benchmark-results.json");
        string summaryMdPath = Path.Join(outputDirectory, "benchmark-summary.md");

        List<BenchmarkRunResult> results = [];
        int totalTrials = models.Count * scenarios.Count * arms.Count * rounds;
        int currentTrial = 0;

        Console.WriteLine(
            "Starting MAF Freehand vs HarnessAgent benchmark: " +
            $"{models.Count} model(s) x {scenarios.Count} task(s) x {arms.Count} arm(s) x {rounds} round(s) = {totalTrials} trials.");
        Console.WriteLine($"Output directory: {outputDirectory}");

        foreach (string model in models)
        {
            foreach (IBenchmarkScenario scenario in scenarios)
            {
                for (int round = 1; round <= rounds; round++)
                {
                    foreach (HarnessArm arm in arms)
                    {
                        currentTrial++;
                        Console.WriteLine(
                            $"\n[{currentTrial}/{totalTrials}] model={model} | task={scenario.Id} | arm={arm} | round={round}");

                        BenchmarkRunResult trialResult = await RunSingleTrialAsync(
                            projectClient,
                            model,
                            arm,
                            scenario,
                            round,
                            reasoningEffort,
                            contextWindowOverride,
                            cancellationToken).ConfigureAwait(false);

                        results.Add(trialResult);
                        PrintTrialLine(trialResult);

                        // Persist incremental results after every trial so long runs never lose data.
                        await File.WriteAllTextAsync(
                            resultsJsonPath,
                            JsonSerializer.Serialize(results, s_jsonIndented),
                            Encoding.UTF8,
                            cancellationToken).ConfigureAwait(false);

                        string markdown = BuildMarkdownSummary(results);
                        await File.WriteAllTextAsync(
                            summaryMdPath,
                            markdown,
                            Encoding.UTF8,
                            cancellationToken).ConfigureAwait(false);

                        // Brief cooldown between trials to avoid tripping per-minute Foundry TPM quotas.
                        await Task.Delay(TimeSpan.FromSeconds(3), cancellationToken).ConfigureAwait(false);
                    }
                }
            }
        }

        Console.WriteLine("\n================ BENCHMARK SUMMARY ================\n");
        Console.WriteLine(BuildMarkdownSummary(results));
        Console.WriteLine($"Saved JSON: {resultsJsonPath}");
        Console.WriteLine($"Saved Markdown: {summaryMdPath}");
        return results;
    }

    private static async Task<BenchmarkRunResult> RunSingleTrialAsync(
        AIProjectClient projectClient,
        string model,
        HarnessArm arm,
        IBenchmarkScenario scenario,
        int round,
        ReasoningEffort? reasoningEffort,
        int? contextWindowOverride,
        CancellationToken cancellationToken)
    {
        string workspace = Path.Join(Path.GetTempPath(), $"fh-bench-{SanitizePathSegment(scenario.Id)}-{arm}-{Guid.NewGuid():N}");
        Directory.CreateDirectory(workspace);

        string taskPrompt = scenario.CreateWorkspace(workspace);
        BuiltHarnessRun? built = null;
        string? errorMessage = null;

        bool containerShutdownVerified = true;
        try
        {
            built = await FreehandAgentFactory.CreateAsync(
                arm,
                projectClient,
                model,
                workspace,
                scenario.BudgetUsd,
                contextWindowOverride ?? scenario.ContextLimitTokens,
                reasoningEffort,
                verboseConsole: false,
                cancellationToken).ConfigureAwait(false);

            // Hard wall-clock safety cap per trial (10 minutes) so a stuck loop cannot hang the matrix.
            using CancellationTokenSource trialCts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            trialCts.CancelAfter(TimeSpan.FromMinutes(10));

            AgentSession session = await built.Agent.CreateSessionAsync(trialCts.Token).ConfigureAwait(false);
            _ = await built.Agent.RunAsync(taskPrompt, session, cancellationToken: trialCts.Token).ConfigureAwait(false);
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
            throw;
        }
        catch (OperationCanceledException)
        {
            errorMessage = "Trial wall-clock timeout (10 minutes exceeded).";
        }
        catch (Exception ex) when (ex is not OutOfMemoryException)
        {
            // Intentionally capture per-trial runtime/API/tool failures so one failed trial records an error row
            // without aborting the rest of the benchmark matrix.
            errorMessage = $"{ex.GetType().Name}: {ex.Message}";
        }
        finally
        {
            // Freeze agent elapsed time before container teardown and external verification.
            built?.Meter.StopTimer();
            if (built is not null)
            {
                try
                {
                    await built.DisposeAndVerifyShutdownAsync(cancellationToken).ConfigureAwait(false);
                }
                catch (Exception ex) when (ex is not OutOfMemoryException && (ex is not OperationCanceledException || !cancellationToken.IsCancellationRequested))
                {
                    containerShutdownVerified = false;
                    errorMessage ??= $"{ex.GetType().Name}: {ex.Message}";
                }
            }
        }

        VerificationResult verification;
        try
        {
            verification = containerShutdownVerified
                ? await scenario.VerifyAsync(workspace, cancellationToken).ConfigureAwait(false)
                : new VerificationResult(false, "FAIL (sandbox container shutdown not confirmed)", errorMessage ?? string.Empty);
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
            throw;
        }
        catch (Exception ex) when (ex is not OutOfMemoryException)
        {
            verification = new VerificationResult(false, $"FAIL (verifier error: {ex.GetType().Name})", ex.Message);
        }
        finally
        {
            ScenarioHelpers.TryDeleteDirectory(workspace);
        }

        UsageMeterChatClient? meter = built?.Meter;
        return new BenchmarkRunResult(
            Model: model,
            Arm: arm.ToString(),
            ScenarioId: scenario.Id,
            Round: round,
            Passed: verification.Passed,
            VerificationSummary: verification.Summary,
            VerificationDetails: verification.Details,
            Turns: meter?.Turns ?? 0,
            TotalToolCalls: meter?.TotalToolCalls ?? 0,
            ToolCallsByName: meter is not null ? new Dictionary<string, int>(meter.ToolCallsByName, StringComparer.Ordinal) : new(StringComparer.Ordinal),
            FirstTurnInputTokens: meter?.FirstTurnInputTokens ?? 0,
            PeakContextTokens: meter?.PeakContextTokens ?? 0,
            InputTokens: meter?.InputTokens ?? 0,
            CachedInputTokens: meter?.CachedInputTokens ?? 0,
            OutputTokens: meter?.OutputTokens ?? 0,
            ReasoningTokens: meter?.ReasoningTokens ?? 0,
            EstimatedCostUsd: meter?.EstimatedCostUsd ?? 0.0,
            ElapsedSeconds: meter?.Elapsed.TotalSeconds ?? 0.0,
            BudgetExceeded: meter?.BudgetExceeded ?? false,
            ContextLimitExceeded: meter?.ContextLimitExceeded ?? false,
            TranscriptEdits: built?.FileHistory?.ModelEditCount ?? 0,
            TranscriptRevertedEdits: built?.FileHistory?.RevertedEditCount ?? 0,
            Compactions: built?.CompactionCounter?.CompactionCount ?? 0,
            ErrorMessage: errorMessage);
    }

    private static string SanitizePathSegment(string value)
    {
        char[] invalid = Path.GetInvalidFileNameChars();
        StringBuilder sb = new(value.Length);
        foreach (char c in value)
        {
            sb.Append(Array.IndexOf(invalid, c) >= 0 || c is '/' or '\\' or ':' ? '_' : c);
        }

        return sb.Length == 0 ? "scenario" : sb.ToString();
    }

    private static void PrintTrialLine(BenchmarkRunResult r)
    {
        string status = r.Passed ? "PASS" : "FAIL";
        string tools = r.ToolCallsByName.Count == 0
            ? "none"
            : string.Join(", ", r.ToolCallsByName.OrderByDescending(kv => kv.Value).Select(kv => $"{kv.Key}={kv.Value}"));
        string extras = string.Create(
            CultureInfo.InvariantCulture,
            $"edits={r.TranscriptEdits}(rev={r.TranscriptRevertedEdits}), compactions={r.Compactions}");
        if (r.BudgetExceeded) { extras += ", BUDGET_HIT"; }
        if (r.ContextLimitExceeded) { extras += ", CTX_LIMIT_HIT"; }
        if (r.ErrorMessage is not null) { extras += $", ERR={r.ErrorMessage}"; }

        Console.WriteLine(string.Create(
            CultureInfo.InvariantCulture,
            $"  -> {status} | turns={r.Turns} | tools=[{tools}] | t1_in={r.FirstTurnInputTokens:N0} | peak={r.PeakContextTokens:N0} | " +
            $"in={r.InputTokens:N0} (cached {r.CachedInputTokens:N0}) | out={r.OutputTokens:N0} (reas {r.ReasoningTokens:N0}) | " +
            $"cost=${r.EstimatedCostUsd:F4} | time={r.ElapsedSeconds:F1}s | {extras}"));
    }

    public static string BuildMarkdownSummary(IReadOnlyList<BenchmarkRunResult> results)
    {
        StringBuilder sb = new();
        sb.AppendLine("# MAF Benchmark Results: Freehand vs DefaultHarness vs LeanHarness");
        sb.AppendLine();

        // 1. Aggregated table by Model x Arm.
        sb.AppendLine("## Aggregate by Model and Arm");
        sb.AppendLine();
        sb.AppendLine("| Model | Arm | Pass Rate | Avg Turn-1 Prefix | Avg Peak Ctx | Avg Input Tok | Avg Output Tok | Avg Turns | Avg Cost ($) | Avg Time (s) | Edits (Rev) | Compactions |");
        sb.AppendLine("| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |");

        foreach (var group in results
            .GroupBy(r => (r.Model, r.Arm))
            .OrderBy(g => g.Key.Model, StringComparer.Ordinal)
            .ThenBy(g => g.Key.Arm, StringComparer.Ordinal))
        {
            List<BenchmarkRunResult> items = [.. group];
            int passed = items.Count(x => x.Passed);
            double passPct = items.Count > 0 ? 100.0 * passed / items.Count : 0.0;
            sb.AppendLine(string.Create(
                CultureInfo.InvariantCulture,
                $"| `{group.Key.Model}` | `{group.Key.Arm}` | {passed}/{items.Count} ({passPct:F0}%) | " +
                $"{items.Average(x => x.FirstTurnInputTokens):N0} | " +
                $"{items.Average(x => x.PeakContextTokens):N0} | " +
                $"{items.Average(x => x.InputTokens):N0} | " +
                $"{items.Average(x => x.OutputTokens):N0} | " +
                $"{items.Average(x => x.Turns):F1} | " +
                $"${items.Average(x => x.EstimatedCostUsd):F4} | " +
                $"{items.Average(x => x.ElapsedSeconds):F1} | " +
                $"{items.Sum(x => x.TranscriptEdits)} ({items.Sum(x => x.TranscriptRevertedEdits)}) | " +
                $"{items.Sum(x => x.Compactions)} |"));
        }

        // 2. Per-trial detailed breakdown.
        sb.AppendLine();
        sb.AppendLine("## Per-Task Breakdown");
        sb.AppendLine();
        sb.AppendLine("| Model | Task | Arm | Round | Result | Turns | Tool Calls | T1 Prefix | Peak Ctx | Cost ($) | Time (s) | Notes |");
        sb.AppendLine("| --- | --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |");

        foreach (BenchmarkRunResult r in results)
        {
            List<string> notes = [];
            if (r.TranscriptEdits > 0) { notes.Add($"edits={r.TranscriptEdits} (rev={r.TranscriptRevertedEdits})"); }
            if (r.Compactions > 0) { notes.Add($"compactions={r.Compactions}"); }
            if (r.BudgetExceeded) { notes.Add("budget hit"); }
            if (r.ContextLimitExceeded) { notes.Add("ctx limit hit"); }
            if (r.ErrorMessage is not null) { notes.Add(r.ErrorMessage.Replace('|', '/')); }
            if (!r.Passed && notes.Count == 0) { notes.Add(r.VerificationSummary.Replace('|', '/')); }

            sb.AppendLine(string.Create(
                CultureInfo.InvariantCulture,
                $"| `{r.Model}` | `{r.ScenarioId}` | `{r.Arm}` | {r.Round} | {(r.Passed ? "PASS" : "FAIL")} | " +
                $"{r.Turns} | {r.TotalToolCalls} | {r.FirstTurnInputTokens:N0} | {r.PeakContextTokens:N0} | " +
                $"${r.EstimatedCostUsd:F4} | {r.ElapsedSeconds:F1} | {string.Join("; ", notes)} |"));
        }

        return sb.ToString();
    }
}
