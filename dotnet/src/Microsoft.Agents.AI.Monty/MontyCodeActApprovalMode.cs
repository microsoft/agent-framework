// Copyright (c) Microsoft. All rights reserved.

namespace Microsoft.Agents.AI.Monty;

/// <summary>
/// Controls approval behavior for Monty-backed <c>execute_code</c> invocations.
/// </summary>
public enum MontyCodeActApprovalMode
{
    /// <summary>
    /// Approval is derived from the provider-owned tools. If any tool requires approval,
    /// <c>execute_code</c> requires approval.
    /// </summary>
    NeverRequire,

    /// <summary>
    /// Every <c>execute_code</c> invocation requires approval.
    /// </summary>
    AlwaysRequire,
}
