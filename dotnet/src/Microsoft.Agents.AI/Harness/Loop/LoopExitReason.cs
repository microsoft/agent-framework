// Copyright (c) Microsoft. All rights reserved.

namespace Microsoft.Agents.AI;

/// <summary>
/// Exit-reason values that <see cref="LoopAgent"/> records in <c>AgentResponse.AdditionalProperties</c> under
/// <see cref="AdditionalPropertiesKey"/>.
/// </summary>
/// <remarks>
/// Exit reasons are recorded on <strong>non-streaming</strong> runs only. In streaming mode the caller assembles the
/// response from the yielded updates, so there is no single <c>AgentResponse</c> for the loop to update.
/// </remarks>
internal static class LoopExitReason
{
    /// <summary>The key under which the loop exit reason is recorded.</summary>
    public const string AdditionalPropertiesKey = "loop_exit_reason";

    /// <summary>The <see cref="LoopAgentOptions.MaxIterations"/> cap was reached before the evaluators stopped the loop.</summary>
    public const string IterationCapReached = "iteration_cap_reached";

    /// <summary>The token budget (<see cref="LoopAgentOptions.MaxTokens"/>) was exhausted before the loop completed.</summary>
    public const string TokenBudgetExceeded = "token_budget_exceeded";

    /// <summary>The wall-clock time budget (<see cref="LoopAgentOptions.MaxDuration"/>) was exhausted before the loop completed.</summary>
    public const string TimeBudgetExceeded = "time_budget_exceeded";
}
