// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ClientModel.Primitives;
using System.Diagnostics.CodeAnalysis;
using Microsoft.Extensions.AI;
using Microsoft.Shared.DiagnosticIds;
using Microsoft.Shared.Diagnostics;
using OpenAI.Decisions;

#pragma warning disable MEAI001 // The MEAI decision API is experimental.

namespace Azure.AI.Extensions.OpenAI;

/// <summary>
/// Provides extension methods for creating <see cref="IDecisionClient"/> instances from <see cref="DecisionsClient"/>
/// obtained through Foundry OpenAI clients.
/// </summary>
public static class ProjectDecisionsClientExtensions
{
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

        // ProjectOpenAIClient.GetDecisionsClient() inherits OpenAIClient.GetDecisionsClient() with the project-scoped
        // endpoint (/api/projects/<project>/openai/v1), where Foundry currently returns 404 for /decisions, while the
        // resource-level /openai/v1/decisions route succeeds with the same pipeline and bearer token. Non-matching
        // endpoints and mock clients pass through untouched. Remove this normalization once Foundry routes
        // /api/projects/<project>/openai/v1/decisions or Azure.AI.Extensions.OpenAI overrides GetDecisionsClient().
        DecisionsClient effectiveClient =
            decisionsClient.Pipeline is { } pipeline && TryGetFoundryResourceEndpoint(decisionsClient.Endpoint) is { } resourceEndpoint
                ? new FoundryResourceDecisionsClient(pipeline, new DecisionsClientOptions { Endpoint = resourceEndpoint })
                : decisionsClient;

        return new OpenAIDecisionClient(effectiveClient, defaultModelId);
    }

    private static Uri? TryGetFoundryResourceEndpoint(Uri? endpoint)
    {
        if (endpoint is not { IsAbsoluteUri: true })
        {
            return null;
        }

        string[] segments = endpoint.AbsolutePath.Trim('/').Split('/');
        if (segments.Length == 5 &&
            string.Equals(segments[0], "api", StringComparison.OrdinalIgnoreCase) &&
            string.Equals(segments[1], "projects", StringComparison.OrdinalIgnoreCase) &&
            !string.IsNullOrEmpty(segments[2]) &&
            string.Equals(segments[3], "openai", StringComparison.OrdinalIgnoreCase) &&
            string.Equals(segments[4], "v1", StringComparison.OrdinalIgnoreCase))
        {
            return new Uri($"{endpoint.GetLeftPart(UriPartial.Authority)}/openai/v1", UriKind.Absolute);
        }

        return null;
    }

    private sealed class FoundryResourceDecisionsClient(ClientPipeline pipeline, DecisionsClientOptions options)
        : DecisionsClient(pipeline, options);
}
