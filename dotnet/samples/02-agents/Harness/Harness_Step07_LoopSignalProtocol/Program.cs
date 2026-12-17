// Copyright (c) Microsoft. All rights reserved.

// This sample shows how to implement a signal protocol as a custom LoopEvaluator for LoopAgent. The agent
// signals that it wants to stop by starting a line with TASK_COMPLETE: or NEED_INPUT:. The parsing lives here
// in the application rather than in the framework, so you can customize the tokens, the matching rules, and
// the exit-reason values for your own use case.
//
// How it works:
//   1. The agent emits "TASK_COMPLETE: <summary>" or "NEED_INPUT: <question>" at the start of a line.
//   2. SignalLoopEvaluator detects the token, records "completed" or "need_input" under the
//      "loop_exit_reason" key of LoopContext.AdditionalProperties, and returns LoopEvaluation.Stop().
//   3. LoopAgent copies that value to the AgentResponse.AdditionalProperties of a non-streaming run, so the
//      caller reads the exit reason without re-parsing the response text.
//
// Iteration-cap precedence: LoopAgent checks MaxIterations before calling the evaluators. When the cap stops
// the loop it records "iteration_cap_reached" and skips the evaluators, so a signal on that last iteration is
// not seen by them. To recognize it, classify the final response explicitly, keeping the framework reason
// intact and treating the signal as a separate application outcome.

#pragma warning disable MAAI001 // Suppress experimental API warnings for Agents AI experiments.

using System.ClientModel.Primitives;
using System.Text.RegularExpressions;
using Azure.AI.Projects;
using Azure.Identity;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;

const string LoopExitReasonKey = "loop_exit_reason";
const string SignalInstructions =
    "When the task is done, start a line with TASK_COMPLETE: and add a summary. " +
    "If you need the user to answer a question, start a line with NEED_INPUT: and add the question. " +
    "Keep the summary or question on the same line as the signal, outside quotations and code blocks.";

var endpoint = Environment.GetEnvironmentVariable("FOUNDRY_PROJECT_ENDPOINT") ?? throw new InvalidOperationException("FOUNDRY_PROJECT_ENDPOINT is not set.");
var deploymentName = Environment.GetEnvironmentVariable("FOUNDRY_MODEL") ?? "gpt-5.4";

var projectClient = new AIProjectClient(
    new Uri(endpoint),
    // WARNING: DefaultAzureCredential is convenient for development but requires careful consideration in production.
    // In production, consider using a specific credential (e.g., ManagedIdentityCredential) to avoid
    // latency issues, unintended credential probing, and potential security risks from fallback mechanisms.
    new DefaultAzureCredential(),
    new AIProjectClientOptions { RetryPolicy = new ClientRetryPolicy(3) });

const string MeetingNotesTask = "Give me one tip for taking useful meeting notes.";

// Run a task that can finish, one that needs input, and the first task again with a cap of one iteration.
(string Prompt, int MaxIterations)[] runs =
[
    (MeetingNotesTask, 3),
    ("Draft a meeting invitation, but ask me for the meeting date before you draft it.", 3),
    (MeetingNotesTask, 1),
];

foreach (var (prompt, maxIterations) in runs)
{
    AIAgent agent = projectClient.AsAIAgent(deploymentName, name: "SignalAgent", instructions: SignalInstructions);
    AIAgent loopAgent = new LoopAgent(
        agent,
        new SignalLoopEvaluator(),
        new LoopAgentOptions { MaxIterations = maxIterations, NonStreamingReturnsLastResponseOnly = true });

    // Exit reasons are recorded on non-streaming runs.
    AgentResponse response = await loopAgent.RunAsync(prompt);
    object? reason = response.AdditionalProperties?.TryGetValue(LoopExitReasonKey, out object? value) == true ? value : null;
    Console.WriteLine($"Exit reason: {reason}");
    Console.WriteLine(response.Text);

    // The cap skipped the evaluator. Classify the last response without changing the exit reason.
    if (reason is "iteration_cap_reached")
    {
        Console.WriteLine($"Final signal: {SignalLoopEvaluator.FindSignal(response)}");
    }

    Console.WriteLine();
}

/// <summary>
/// A <see cref="LoopEvaluator"/> that stops the loop when the agent emits a TASK_COMPLETE: or NEED_INPUT: signal,
/// recording the matching exit reason, and otherwise continues.
/// </summary>
internal sealed partial class SignalLoopEvaluator : LoopEvaluator
{
    private const string TaskCompleteToken = "TASK_COMPLETE:";
    private const string NeedInputToken = "NEED_INPUT:";

    public override ValueTask<LoopEvaluation> EvaluateAsync(LoopContext context, CancellationToken cancellationToken = default)
    {
        if (FindSignal(context.LastResponse) is not { } signal)
        {
            return new(LoopEvaluation.Continue());
        }

        context.AdditionalProperties["loop_exit_reason"] = signal.ExitReason;
        return new(LoopEvaluation.Stop());
    }

    /// <summary>
    /// Scans assistant-role messages for a terminal signal at the start of a line, ignoring fenced code blocks.
    /// </summary>
    /// <remarks>
    /// Only assistant messages are scanned, so user-role feedback injected by the loop between iterations cannot trigger
    /// a false positive. TASK_COMPLETE: wins over NEED_INPUT:.
    /// </remarks>
    /// <returns>The exit reason and the text after the token, or <see langword="null"/> when no signal is present.</returns>
    public static (string ExitReason, string Text)? FindSignal(AgentResponse response)
    {
        string fence = "";
        (string ExitReason, string Text)? needInput = null;
        foreach (ChatMessage message in response.Messages)
        {
            if (message.Role != ChatRole.Assistant)
            {
                continue;
            }

            foreach (string rawLine in message.Text.Split('\n'))
            {
                string line = rawLine.TrimStart(' ', '\t').TrimEnd('\r');
                Match marker = FenceRegex().Match(line);
                if (fence.Length > 0)
                {
                    // Inside a fenced block: only a matching closing fence with nothing after it ends the block.
                    if (marker.Success && marker.Groups[1].Value.StartsWith(fence, StringComparison.Ordinal) && string.IsNullOrWhiteSpace(marker.Groups[2].Value))
                    {
                        fence = "";
                    }

                    continue;
                }

                if (marker.Success)
                {
                    fence = marker.Groups[1].Value;
                    continue;
                }

                if (line.StartsWith(TaskCompleteToken, StringComparison.Ordinal))
                {
                    return ("completed", line[TaskCompleteToken.Length..].Trim());
                }

                if (needInput is null && line.StartsWith(NeedInputToken, StringComparison.Ordinal))
                {
                    needInput = ("need_input", line[NeedInputToken.Length..].Trim());
                }
            }
        }

        return needInput;
    }

    [GeneratedRegex("^(`{3,}|~{3,})(.*)$")]
    private static partial Regex FenceRegex();
}

// Example output (the model's replies may vary):
// Exit reason: completed
// TASK_COMPLETE: Record each action item with its owner and due date.
//
// Exit reason: need_input
// NEED_INPUT: What date is the meeting?
//
// Exit reason: iteration_cap_reached
// TASK_COMPLETE: Record each action item with its owner and due date.
// Final signal: (completed, Record each action item with its owner and due date.)
