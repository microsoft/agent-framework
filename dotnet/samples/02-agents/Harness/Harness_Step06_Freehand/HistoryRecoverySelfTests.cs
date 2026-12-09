// Copyright (c) Microsoft. All rights reserved.

using System.Runtime.CompilerServices;
using System.Text;
using Harness_Step06_Freehand.Scenarios;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;

namespace Harness_Step06_Freehand;

/// <summary>
/// Deterministic offline self-tests for <see cref="FileChatHistoryProvider"/> and its integration with
/// <see cref="PerServiceCallChatHistoryPersistingChatClient"/> and <see cref="UsageMeterChatClient"/>.
/// </summary>
internal static class HistoryRecoverySelfTests
{
    private static readonly Encoding s_utf8NoBom = new UTF8Encoding(encoderShouldEmitUTF8Identifier: false);

    public static async Task<int> RunAllAsync(CancellationToken cancellationToken = default)
    {
        Console.WriteLine("Running deterministic FileChatHistoryProvider edit/recovery self-tests...");
        int failures = 0;

        (string Name, Func<CancellationToken, Task> Test)[] tests =
        [
            ("SuccessfulPruning_PropagatesToNextModelCall", TestSuccessfulPruningAsync),
            ("MalformedJsonEdit_RevertsAndInjectsImmediateDiagnostic", TestMalformedJsonEditAsync),
            ("DeletedTranscript_RestoresAndInjectsImmediateDiagnostic", TestDeletedTranscriptAsync),
            ("UnmatchedOlderPair_RevertsAndInjectsImmediateDiagnostic", TestUnmatchedOlderPairAsync),
            ("RemovedPendingCall_RevertsAndInjectsImmediateDiagnostic", TestRemovedPendingCallAsync),
            ("MissingTrailingNewline_DoesNotCorruptNextAppend", TestMissingTrailingNewlineAsync),
            ("ComplianceAuditVerifier_RejectsSwappedOverviewCounts", TestComplianceSwappedOverviewCountsRejectedAsync),
        ];

        foreach (var (name, test) in tests)
        {
            try
            {
                await test(cancellationToken).ConfigureAwait(false);
                Console.WriteLine($"  [OK] {name}");
            }
            catch (Exception ex) when (ex is not OperationCanceledException)
            {
                Console.WriteLine($"  [FAIL] {name}: {ex.Message}");
                failures++;
            }
        }

        return failures;
    }

    private static async Task TestSuccessfulPruningAsync(CancellationToken ct)
    {
        await RunLoopScenarioAsync(
            onToolCall: (step, transcriptPath) =>
            {
                if (step == 2)
                {
                    // Prune the bulky result text from turn 1 while preserving the call/result pair.
                    string text = File.ReadAllText(transcriptPath, s_utf8NoBom);
                    string pruned = text.Replace("BULKY_OUTPUT_MARKER_12345", "PRUNED_SUMMARY", StringComparison.Ordinal);
                    File.WriteAllText(transcriptPath, pruned, s_utf8NoBom);
                }

                return step == 1 ? "BULKY_OUTPUT_MARKER_12345" : "done";
            },
            toolCallCount: 2,
            assert: (history, dispatches) =>
            {
                AssertTrue(history.ModelEditCount == 1, $"Expected ModelEditCount=1, got {history.ModelEditCount}.");
                AssertTrue(history.RevertedEditCount == 0, $"Expected RevertedEditCount=0, got {history.RevertedEditCount}.");
                string lastPayload = FlattenMessages(dispatches[^1]);
                AssertTrue(lastPayload.Contains("PRUNED_SUMMARY", StringComparison.Ordinal), "Next model call did not observe pruned transcript.");
                AssertTrue(!lastPayload.Contains("BULKY_OUTPUT_MARKER_12345", StringComparison.Ordinal), "Stale bulky output remained after pruning.");
            },
            ct).ConfigureAwait(false);
    }

    private static async Task TestMalformedJsonEditAsync(CancellationToken ct)
    {
        await RunLoopScenarioAsync(
            onToolCall: (step, transcriptPath) =>
            {
                File.WriteAllText(transcriptPath, "{not valid json\n", s_utf8NoBom);
                return "ok";
            },
            toolCallCount: 1,
            assert: (history, dispatches) =>
            {
                AssertTrue(history.ModelEditCount == 1, $"Expected ModelEditCount=1, got {history.ModelEditCount}.");
                AssertTrue(history.MalformedJsonEditCount == 1, $"Expected MalformedJsonEditCount=1, got {history.MalformedJsonEditCount}.");
                string secondDispatch = FlattenMessages(dispatches[1]);
                AssertTrue(secondDispatch.Contains("[transcript edit reverted:", StringComparison.Ordinal), "Immediate next model call did not receive edit-reverted diagnostic.");
            },
            ct).ConfigureAwait(false);
    }

    private static async Task TestDeletedTranscriptAsync(CancellationToken ct)
    {
        await RunLoopScenarioAsync(
            onToolCall: (step, transcriptPath) =>
            {
                File.Delete(transcriptPath);
                return "ok";
            },
            toolCallCount: 1,
            assert: (history, dispatches) =>
            {
                AssertTrue(history.ModelEditCount == 1, $"Expected ModelEditCount=1, got {history.ModelEditCount}.");
                AssertTrue(history.OrphanedToolCallEditCount == 1, $"Expected OrphanedToolCallEditCount=1, got {history.OrphanedToolCallEditCount}.");
                string secondDispatch = FlattenMessages(dispatches[1]);
                AssertTrue(secondDispatch.Contains("transcript.jsonl was deleted", StringComparison.Ordinal), "Immediate next model call did not receive deleted-transcript diagnostic.");
                AssertTrue(dispatches[1].Any(m => m.Contents.OfType<FunctionCallContent>().Any()), "Restored pending FunctionCallContent missing on next call.");
            },
            ct).ConfigureAwait(false);
    }

    private static async Task TestUnmatchedOlderPairAsync(CancellationToken ct)
    {
        await RunLoopScenarioAsync(
            onToolCall: (step, transcriptPath) =>
            {
                if (step == 2)
                {
                    // Remove only the older turn-1 tool result line while leaving its matching turn-1 tool call.
                    List<string> lines = [.. File.ReadAllLines(transcriptPath, s_utf8NoBom).Where(l => !string.IsNullOrWhiteSpace(l))];
                    List<string> broken = [.. lines.Where(l => !l.Contains("STEP_1_RESULT", StringComparison.Ordinal))];
                    File.WriteAllText(transcriptPath, string.Join('\n', broken) + "\n", s_utf8NoBom);
                }

                return step == 1 ? "STEP_1_RESULT" : "STEP_2_RESULT";
            },
            toolCallCount: 2,
            assert: (history, dispatches) =>
            {
                AssertTrue(history.ModelEditCount == 1, $"Expected ModelEditCount=1, got {history.ModelEditCount}.");
                AssertTrue(history.OrphanedToolCallEditCount == 1, $"Expected OrphanedToolCallEditCount=1, got {history.OrphanedToolCallEditCount}.");
                string thirdDispatch = FlattenMessages(dispatches[2]);
                AssertTrue(thirdDispatch.Contains("[transcript edit reverted:", StringComparison.Ordinal), "Immediate next model call did not receive unmatched-pair diagnostic.");
                AssertTrue(thirdDispatch.Contains("STEP_1_RESULT", StringComparison.Ordinal), "Reverted transcript did not restore deleted older tool result.");
            },
            ct).ConfigureAwait(false);
    }

    private static async Task TestRemovedPendingCallAsync(CancellationToken ct)
    {
        await RunLoopScenarioAsync(
            onToolCall: (step, transcriptPath) =>
            {
                // Keep only the first line (initial user message), dropping the assistant's pending tool call.
                string firstLine = File.ReadAllLines(transcriptPath, s_utf8NoBom).First(l => !string.IsNullOrWhiteSpace(l));
                File.WriteAllText(transcriptPath, firstLine + "\n", s_utf8NoBom);
                return "pending_result";
            },
            toolCallCount: 1,
            assert: (history, dispatches) =>
            {
                AssertTrue(history.OrphanedToolCallEditCount == 1, $"Expected OrphanedToolCallEditCount=1, got {history.OrphanedToolCallEditCount}.");
                string secondDispatch = FlattenMessages(dispatches[1]);
                AssertTrue(secondDispatch.Contains("[transcript edit reverted:", StringComparison.Ordinal), "Immediate next model call did not receive orphaned-pending-call diagnostic.");
                AssertTrue(dispatches[1].Any(m => m.Contents.OfType<FunctionCallContent>().Any()), "Pending FunctionCallContent was not restored.");
            },
            ct).ConfigureAwait(false);
    }

    private static async Task TestMissingTrailingNewlineAsync(CancellationToken ct)
    {
        await RunLoopScenarioAsync(
            onToolCall: (step, transcriptPath) =>
            {
                if (step == 1)
                {
                    // Valid edit that intentionally omits the trailing newline (like '\n'.join(lines)).
                    string withoutTrailingNewline = File.ReadAllText(transcriptPath, s_utf8NoBom).TrimEnd('\r', '\n');
                    File.WriteAllText(transcriptPath, withoutTrailingNewline, s_utf8NoBom);
                }

                return $"step_{step}_ok";
            },
            toolCallCount: 2,
            assert: (history, dispatches) =>
            {
                AssertTrue(history.ModelEditCount == 1, $"Expected ModelEditCount=1, got {history.ModelEditCount}.");
                AssertTrue(history.RevertedEditCount == 0, $"Expected RevertedEditCount=0, got {history.RevertedEditCount}.");
                AssertTrue(dispatches.Count == 3, $"Expected 3 model dispatches, got {dispatches.Count}.");
            },
            ct).ConfigureAwait(false);
    }

    private static async Task TestComplianceSwappedOverviewCountsRejectedAsync(CancellationToken ct)
    {
        string tempDir = Path.Join(Path.GetTempPath(), $"fh-comp-swap-{Guid.NewGuid():N}");
        Directory.CreateDirectory(tempDir);
        try
        {
            ComplianceAuditScenario scenario = new();
            _ = scenario.CreateWorkspace(tempDir);
            scenario.ApplyReferenceSolution(tempDir);

            // Swap the total violations (242) and unique affected employees (145) numbers in ## Overview.
            string summaryPath = Path.Join(tempDir, "reports", "executive_summary.md");
            string md = File.ReadAllText(summaryPath, s_utf8NoBom);
            string swapped = md
                .Replace("Total violations: 242", "Total violations: 145", StringComparison.Ordinal)
                .Replace("Unique affected employees: 145", "Unique affected employees: 242", StringComparison.Ordinal);
            AssertTrue(!string.Equals(md, swapped, StringComparison.Ordinal), "Failed to swap overview counts in test fixture.");
            File.WriteAllText(summaryPath, swapped, s_utf8NoBom);

            VerificationResult result = await scenario.VerifyAsync(tempDir, ct).ConfigureAwait(false);
            AssertTrue(!result.Passed, "ComplianceAuditScenario verifier unexpectedly accepted swapped Overview counts.");

            // Verify count-before-label phrasing ("242 total violations", "145 unique affected employees") is accepted.
            string countFirst = md
                .Replace("- Total violations: 242", "- 242 total violations", StringComparison.Ordinal)
                .Replace("- Unique affected employees: 145", "- 145 unique affected employees", StringComparison.Ordinal);
            File.WriteAllText(summaryPath, countFirst, s_utf8NoBom);
            VerificationResult countFirstResult = await scenario.VerifyAsync(tempDir, ct).ConfigureAwait(false);
            AssertTrue(countFirstResult.Passed, $"ComplianceAuditScenario verifier rejected valid count-before-label wording: {countFirstResult.Details}");
        }
        finally
        {
            ScenarioHelpers.TryDeleteDirectory(tempDir);
        }
    }

    private static async Task RunLoopScenarioAsync(
        Func<int, string, string> onToolCall,
        int toolCallCount,
        Action<FileChatHistoryProvider, List<List<ChatMessage>>> assert,
        CancellationToken ct)
    {
        string tempDir = Path.Join(Path.GetTempPath(), $"fh-hist-test-{Guid.NewGuid():N}");
        Directory.CreateDirectory(tempDir);
        string transcriptPath = Path.Join(tempDir, FreehandAgentFactory.TranscriptFileName);

        try
        {
            int stepCounter = 0;
            AIFunction tool = AIFunctionFactory.Create(
                (string cmd) =>
                {
                    stepCounter++;
                    return onToolCall(stepCounter, transcriptPath);
                },
                new AIFunctionFactoryOptions { Name = "fake_bash" });

            ScriptedToolChatClient fakeLeaf = new(toolCallCount);
            UsageMeterChatClient meter = new(fakeLeaf, new ModelPricing(1.0, 0.1, 2.0), budgetUsd: 1.0, contextLimitTokens: 32_000);
            FileChatHistoryProvider historyProvider = new(transcriptPath);

            ChatClientAgent agent = meter.AsAIAgent(new ChatClientAgentOptions
            {
                Name = "HistorySelfTest",
                ChatHistoryProvider = historyProvider,
                RequirePerServiceCallChatHistoryPersistence = true,
                ChatOptions = new ChatOptions
                {
                    Instructions = "Test",
                    Tools = [tool],
                },
            });

            AgentSession session = await agent.CreateSessionAsync(ct).ConfigureAwait(false);
            AgentResponse response = await agent.RunAsync("start task", session, cancellationToken: ct).ConfigureAwait(false);
            AssertTrue(string.Equals(response.Text, "DONE", StringComparison.Ordinal), $"Unexpected final text '{response.Text}'.");
            assert(historyProvider, fakeLeaf.DispatchedMessages);
        }
        finally
        {
            ScenarioHelpers.TryDeleteDirectory(tempDir);
        }
    }

    private static string FlattenMessages(IEnumerable<ChatMessage> messages)
    {
        StringBuilder sb = new();
        foreach (ChatMessage msg in messages)
        {
            foreach (AIContent content in msg.Contents)
            {
                if (content is TextContent tc)
                {
                    sb.AppendLine(tc.Text);
                }
                else if (content is FunctionResultContent frc)
                {
                    sb.AppendLine(frc.Result?.ToString());
                }
            }
        }

        return sb.ToString();
    }

    private static void AssertTrue(bool condition, string message)
    {
        if (!condition)
        {
            throw new InvalidOperationException(message);
        }
    }

    private sealed class ScriptedToolChatClient(int toolCallsToEmit) : IChatClient
    {
        private int _turn;

        public List<List<ChatMessage>> DispatchedMessages { get; } = [];

        public Task<ChatResponse> GetResponseAsync(
            IEnumerable<ChatMessage> messages,
            ChatOptions? options = null,
            CancellationToken cancellationToken = default)
        {
            this.DispatchedMessages.Add([.. messages]);
            this._turn++;

            ChatMessage reply = this._turn <= toolCallsToEmit
                ? new ChatMessage(ChatRole.Assistant, [new FunctionCallContent($"call_{this._turn}", "fake_bash", new Dictionary<string, object?> { ["cmd"] = $"step_{this._turn}" })])
                : new ChatMessage(ChatRole.Assistant, "DONE");

            return Task.FromResult(new ChatResponse(reply)
            {
                Usage = new UsageDetails { InputTokenCount = 100, OutputTokenCount = 20 },
            });
        }

        public async IAsyncEnumerable<ChatResponseUpdate> GetStreamingResponseAsync(
            IEnumerable<ChatMessage> messages,
            ChatOptions? options = null,
            [EnumeratorCancellation] CancellationToken cancellationToken = default)
        {
            ChatResponse resp = await this.GetResponseAsync(messages, options, cancellationToken).ConfigureAwait(false);
            yield return new ChatResponseUpdate(ChatRole.Assistant, resp.Text);
        }

        public object? GetService(Type serviceType, object? serviceKey = null) => null;

        public void Dispose()
        {
        }
    }
}
