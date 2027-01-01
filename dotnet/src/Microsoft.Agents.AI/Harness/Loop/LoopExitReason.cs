// Copyright (c) Microsoft. All rights reserved.

namespace Microsoft.Agents.AI;

/// <summary>
/// Exit-reason values that <see cref="LoopAgent"/> records in <c>AgentResponse.AdditionalProperties</c> under
/// <see cref="AdditionalPropertiesKey"/>.
/// </summary>
/// <remarks>
/// The framework records only the reasons it owns: <see cref="IterationCapReached"/> when the
/// <see cref="LoopAgentOptions.MaxIterations"/> cap stops the loop, and <see cref="Completed"/> when an
/// <see cref="AIJudgeLoopEvaluator"/> decides the request was answered. A custom <see cref="LoopEvaluator"/> can record
/// its own reason by writing it to <see cref="LoopContext.AdditionalProperties"/> under the same key before returning
/// <see cref="LoopEvaluation.Stop"/>.
/// </remarks>
internal static class LoopExitReason
{
    /// <summary>The key under which the loop exit reason is recorded.</summary>
    public const string AdditionalPropertiesKey = "loop_exit_reason";

    /// <summary>An <see cref="AIJudgeLoopEvaluator"/> decided the request was answered.</summary>
    public const string Completed = "completed";

    /// <summary>The <see cref="LoopAgentOptions.MaxIterations"/> cap stopped the loop.</summary>
    public const string IterationCapReached = "iteration_cap_reached";
}
