// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ClientModel.Primitives;
using System.Diagnostics.CodeAnalysis;
using Microsoft.Shared.DiagnosticIds;
using Microsoft.Shared.Diagnostics;
using OpenAI.Decisions;

namespace Azure.AI.Extensions.OpenAI;

/// <summary>
/// Provides extension methods for obtaining an OpenAI <see cref="DecisionsClient"/> configured for a Foundry project.
/// </summary>
public static class ProjectDecisionsClientExtensions
{
    /// <summary>
    /// Gets a <see cref="DecisionsClient"/> configured for the Foundry resource's OpenAI decisions endpoint.
    /// </summary>
    /// <param name="projectOpenAIClient">The Foundry project OpenAI client.</param>
    /// <returns>
    /// A <see cref="DecisionsClient"/> that reuses <paramref name="projectOpenAIClient"/>'s authenticated pipeline and can
    /// be adapted with <c>Microsoft.Extensions.AI.OpenAIClientExtensions.AsIDecisionClient</c>.
    /// </returns>
    /// <exception cref="ArgumentNullException"><paramref name="projectOpenAIClient"/> is <see langword="null"/>.</exception>
    [Experimental(DiagnosticIds.Experiments.AIOpenAIResponses)]
    public static DecisionsClient GetProjectDecisionsClient(this ProjectOpenAIClient projectOpenAIClient)
    {
        Throw.IfNull(projectOpenAIClient);

        DecisionsClient decisionsClient = projectOpenAIClient.GetDecisionsClient();

        // ProjectOpenAIClient.GetDecisionsClient() inherits OpenAIClient.GetDecisionsClient() with the project-scoped
        // endpoint (/api/projects/<project>/openai/v1), where Foundry currently returns 404 for /decisions, while the
        // resource-level /openai/v1/decisions route succeeds with the same pipeline and bearer token. Returning a
        // normalized DecisionsClient lets callers chain directly into Microsoft.Extensions.AI.OpenAI's official
        // AsIDecisionClient(...) without competing extension overloads. Non-matching endpoints and mock clients pass
        // through untouched. Remove this normalization once Foundry routes /api/projects/<project>/openai/v1/decisions
        // or Azure.AI.Extensions.OpenAI ships GetProjectDecisionsClient().
        return decisionsClient.Pipeline is { } pipeline && TryGetFoundryResourceEndpoint(decisionsClient.Endpoint) is { } resourceEndpoint
            ? new FoundryResourceDecisionsClient(pipeline, new DecisionsClientOptions { Endpoint = resourceEndpoint })
            : decisionsClient;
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
