// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Diagnostics.CodeAnalysis;
using Microsoft.Extensions.AI;
using Microsoft.Shared.DiagnosticIds;
using Microsoft.Shared.Diagnostics;
using OpenAI.Decisions;

#pragma warning disable MEAI001 // The MEAI decision API is experimental.

namespace Azure.AI.Extensions.OpenAI;

/// <summary>
/// Provides extension methods for creating <see cref="IDecisionClient"/> instances from Foundry OpenAI clients.
/// </summary>
public static class ProjectDecisionsClientExtensions
{
    /// <summary>
    /// Gets an <see cref="IDecisionClient"/> for use with this <see cref="ProjectOpenAIClient"/>.
    /// </summary>
    /// <param name="projectOpenAIClient">The Foundry project OpenAI client.</param>
    /// <param name="defaultModelId">The optional default model (deployment) ID to use when <see cref="DecisionOptions.ModelId"/> is not specified.</param>
    /// <returns>An <see cref="IDecisionClient"/> backed by the project's <see cref="DecisionsClient"/>.</returns>
    /// <exception cref="ArgumentNullException"><paramref name="projectOpenAIClient"/> is <see langword="null"/>.</exception>
    [Experimental(DiagnosticIds.Experiments.AIDecisions, UrlFormat = DiagnosticIds.UrlFormat)]
    public static IDecisionClient AsIDecisionClient(this ProjectOpenAIClient projectOpenAIClient, string? defaultModelId = null)
    {
        Throw.IfNull(projectOpenAIClient);
        return new OpenAIDecisionClient(projectOpenAIClient.GetDecisionsClient(), defaultModelId);
    }

    /// <summary>
    /// Gets an <see cref="IDecisionClient"/> for use with a <see cref="DecisionsClient"/> obtained from a Foundry project client.
    /// </summary>
    /// <typeparam name="TDecisionsClient">The decisions client type.</typeparam>
    /// <param name="decisionsClient">The client.</param>
    /// <param name="defaultModelId">The optional default model (deployment) ID to use when <see cref="DecisionOptions.ModelId"/> is not specified.</param>
    /// <returns>An <see cref="IDecisionClient"/> that can be used to request decisions via the <see cref="DecisionsClient"/>.</returns>
    /// <exception cref="ArgumentNullException"><paramref name="decisionsClient"/> is <see langword="null"/>.</exception>
    // Generic on TDecisionsClient rather than taking DecisionsClient directly so C# overload resolution prefers
    // Microsoft.Extensions.AI.OpenAIDecisionClientExtensions.AsIDecisionClient(this DecisionsClient, ...) (or the
    // future Microsoft.Extensions.AI.OpenAI overload) when both namespaces are imported, avoiding CS0121 ambiguity.
    [Experimental(DiagnosticIds.Experiments.AIDecisions, UrlFormat = DiagnosticIds.UrlFormat)]
    public static IDecisionClient AsIDecisionClient<TDecisionsClient>(this TDecisionsClient decisionsClient, string? defaultModelId = null)
        where TDecisionsClient : DecisionsClient
    {
        Throw.IfNull(decisionsClient);
        return new OpenAIDecisionClient(decisionsClient, defaultModelId);
    }
}
